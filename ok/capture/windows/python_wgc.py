"""WinRT/ctypes implementation of a single WGC session."""
import ctypes
import threading
import time
from functools import lru_cache

import cv2
import numpy as np

from ok.util.logger import Logger

logger = Logger.get_logger(__name__)
PBYTE = ctypes.POINTER(ctypes.c_ubyte)


class PythonWGCSession:
    @property
    def pixel_format(self):
        from ok.rotypes.Windows.Graphics.DirectX import DirectXPixelFormat
        return DirectXPixelFormat.B8G8R8A8UIntNormalized

    def read_mapped_frame(self, mapinfo):
        mapped = np.ctypeslib.as_array(ctypes.cast(mapinfo.pData, PBYTE),
                                       (self.last_size.Height, mapinfo.RowPitch // 4, 4))[:, :self.last_size.Width]
        # One pass copies out of the mapped buffer and drops alpha, giving a
        # contiguous BGR frame instead of a strided view of a BGRA copy.
        return cv2.cvtColor(mapped, cv2.COLOR_BGRA2BGR)

    def __init__(self):
        self.lock = threading.RLock()
        self.frame_event = threading.Event()
        self.frame_requested = threading.Event()
        self.last_frame_time = time.time()
        self._received_at = 0.0
        self.closed = False
        self.failure = ""
        self._allocation_retry_at = 0.0
        self.cputex = None
        self.frame_pool = None
        self.session = None
        self.item = None
        self.rtdevice = None
        self.dxdevice = None
        self.immediatedc = None
        self.last_frame = None
        self.last_size = None

    def start(self, capture_hwnd, capture_cursor, no_border):
        from ok.capture.windows import d3d11
        from ok.rotypes import IInspectable
        from ok.rotypes.Windows.Foundation import TypedEventHandler
        from ok.rotypes.Windows.Graphics.Capture import Direct3D11CaptureFramePool, \
            IGraphicsCaptureItemInterop, \
            IGraphicsCaptureItem, GraphicsCaptureItem, IGraphicsCaptureSession5
        from ok.rotypes.Windows.Graphics.DirectX.Direct3D11 import IDirect3DDevice, \
            IDirect3DDxgiInterfaceAccess
        from ok.rotypes.roapi import GetActivationFactory

        self.d3d11 = d3d11
        self.IDirect3DDxgiInterfaceAccess = IDirect3DDxgiInterfaceAccess

        interop = GetActivationFactory('Windows.Graphics.Capture.GraphicsCaptureItem').astype(
            IGraphicsCaptureItemInterop)
        self.rtdevice = IDirect3DDevice()
        self.dxdevice = self.d3d11.ID3D11Device()
        self.immediatedc = self.d3d11.ID3D11DeviceContext()
        self.create_device()
        item = interop.CreateForWindow(capture_hwnd, IGraphicsCaptureItem.GUID)
        self.item = item
        self.last_size = item.Size
        delegate = TypedEventHandler(GraphicsCaptureItem, IInspectable).delegate(
            self._on_closed)
        self.evtoken = item.add_Closed(delegate)

        self.frame_pool = Direct3D11CaptureFramePool.CreateFreeThreaded(
            self.rtdevice, self.pixel_format, 1, item.Size)
        self.session = self.frame_pool.CreateCaptureSession(item)
        pool = self.frame_pool
        pool.add_FrameArrived(
            TypedEventHandler(Direct3D11CaptureFramePool, IInspectable).delegate(
                self.frame_arrived_callback))
        self.session.IsCursorCaptureEnabled = capture_cursor
        try:
            self.session.astype(IGraphicsCaptureSession5).MinUpdateInterval = 0
        except (OSError, TypeError, NotImplementedError):
            # Earlier Windows releases only support the default cadence.
            pass
        if no_border:
            self.session.IsBorderRequired = False
        self.session.StartCapture()

    def _on_closed(self, *args):
        with self.lock:
            self.closed = True
            self.cancel()

    @property
    def stale(self):
        return time.time() - self.last_frame_time > 10

    def request(self):
        with self.lock:
            self.last_frame = None
            self.frame_event.clear()
            self.frame_requested.set()

    def wait(self, timeout):
        self.frame_event.wait(timeout)
        with self.lock:
            frame, self.last_frame = self.last_frame, None
            if frame is not None and time.monotonic() - self._received_at > 2:
                self.request()
                return None
            return frame

    def cancel(self):
        with self.lock:
            self.frame_requested.clear()
            self.frame_event.set()
            self.last_frame = None

    def frame_arrived_callback(self, *args):
        next_frame = None
        frame = None
        with self.lock:
            if self.closed:
                return
            try:
                if self.frame_pool is not None:
                    next_frame = self.frame_pool.TryGetNextFrame()
                if next_frame is not None:
                    self.last_frame_time = time.time()
                # Keep close() from releasing the D3D context while the frame is mapped.
                if next_frame is not None and self.frame_requested.is_set():
                    received_at = time.monotonic()
                    if self._allocation_retry_at and received_at < self._allocation_retry_at:
                        return
                    frame = self.convert_dx_frame(next_frame)
            except Exception as e:
                # OpenCV reports a failed BGR output allocation as StsNoMem (-4).
                # Drop one frame first. A persistent failure must wake the
                # reader and let it retire this session outside the callback.
                if isinstance(e, MemoryError) or (isinstance(e, cv2.error) and getattr(e, "code", None) == -4):
                    if self._allocation_retry_at:
                        self.failure = "frame allocation failed twice"
                        self._on_closed()
                    else:
                        self._allocation_retry_at = time.monotonic() + 0.25
                    return
                logger.error(f"frame_arrived_callback error {e}", e)
                return
            finally:
                if next_frame is not None and hasattr(next_frame, 'Close'):
                    next_frame.Close()
            if frame is not None:
                self._allocation_retry_at = 0.0
                self._received_at = received_at
                self.last_frame = frame
                self.frame_requested.clear()
                self.frame_event.set()

    def convert_dx_frame(self, frame):
        dxdevice = self.dxdevice
        immediate_dc = self.immediatedc
        if not frame or dxdevice is None or immediate_dc is None:
            return None

        need_reset_framepool = False
        need_reset_device = False

        if frame.ContentSize.Width != self.last_size.Width or frame.ContentSize.Height != self.last_size.Height:
            need_reset_framepool = True
            self.last_size = frame.ContentSize

        if need_reset_framepool:
            logger.info('need_reset_framepool')
            self.reset_framepool(frame.ContentSize)
            return None

        tex = None
        mapped = False
        try:
            tex = frame.Surface.astype(self.IDirect3DDxgiInterfaceAccess).GetInterface(
                self.d3d11.ID3D11Texture2D.GUID).astype(self.d3d11.ID3D11Texture2D)

            if self.cputex is None:
                desc = tex.GetDesc()
                desc.Usage = self.d3d11.D3D11_USAGE_STAGING
                desc.CPUAccessFlags = self.d3d11.D3D11_CPU_ACCESS_READ
                desc.BindFlags = 0
                desc.MiscFlags = 0
                self.cputex = dxdevice.CreateTexture2D(ctypes.byref(desc), None)

            immediate_dc.CopyResource(self.cputex, tex)
            mapinfo = immediate_dc.Map(self.cputex, 0, self.d3d11.D3D11_MAP_READ, 0)
            mapped = True
            return self.read_mapped_frame(mapinfo)
        except OSError as e:
            if e.winerror == self.d3d11.DXGI_ERROR_DEVICE_REMOVED or e.winerror == self.d3d11.DXGI_ERROR_DEVICE_RESET:
                need_reset_framepool = True
                need_reset_device = True
                logger.error('convert_dx_frame win error', e)
            else:
                raise e
        finally:
            if mapped:
                immediate_dc.Unmap(self.cputex, 0)
            if tex is not None:
                tex.Release()

        if need_reset_framepool:
            self.reset_framepool(frame.ContentSize, need_reset_device)
        return None


    def create_device(self):
        from ok.rotypes.Windows.Graphics.DirectX.Direct3D11 import CreateDirect3D11DeviceFromDXGIDevice
        self.d3d11.D3D11CreateDevice(
            None,
            self.d3d11.D3D_DRIVER_TYPE_HARDWARE,
            None,
            self.d3d11.D3D11_CREATE_DEVICE_BGRA_SUPPORT,
            None,
            0,
            self.d3d11.D3D11_SDK_VERSION,
            ctypes.byref(self.dxdevice),
            None,
            ctypes.byref(self.immediatedc)
        )
        self.rtdevice = CreateDirect3D11DeviceFromDXGIDevice(self.dxdevice)
        self.evtoken = None

    def close(self):
        with self.lock:
            self.closed = True
            self.cancel()
            if self.frame_pool is not None:
                self.frame_pool.Close()
                self.frame_pool = None
            if self.session is not None:
                self.session.Close()
                self.session = None
            self.item = None
            if self.rtdevice:
                self.rtdevice.Release()
                self.rtdevice = None
            if self.dxdevice:
                self.dxdevice.Release()
                self.dxdevice = None
            if self.immediatedc:
                self.immediatedc.Release()
                self.immediatedc = None
            if self.cputex:
                self.cputex.Release()
                self.cputex = None

    def reset_framepool(self, size, reset_device=False):
        logger.info(f'reset_framepool')
        if self.cputex:
            self.cputex.Release()
            self.cputex = None
        if reset_device:
            self.create_device()
        self.frame_pool.Recreate(self.rtdevice,
                                 self.pixel_format, 2, size)


@lru_cache(maxsize=1)
def _half_float_tables():
    """Map every binary16 encoding to an SDR color or linear alpha byte.

    Algorithm reference: BetterGI HdrToSdrShader at commit
    4118e28f3d0e071d49dadf56762441342680f321:
    https://github.com/babalae/better-genshin-impact/blob/4118e28f3d0e071d49dadf56762441342680f321/Fischless.GameCapture/Graphics/Helpers/HdrToSdrShader.cs
    Uses quarter exposure and Chilliant's linear-to-sRGB approximation.
    This independent NumPy implementation tabulates the math once, avoiding
    full-frame floating-point temporaries and square roots on every capture.
    """
    values = np.arange(65536, dtype=np.uint16).view(np.float16).astype(np.float32)
    np.nan_to_num(values, copy=False, nan=0.0, posinf=65504.0, neginf=0.0)
    alpha = np.rint(np.clip(values, 0, 1) * 255).astype(np.uint8)
    linear = np.clip(values * 0.25, 0, 1)
    root = np.sqrt(linear)
    fourth_root = np.sqrt(root)
    eighth_root = np.sqrt(fourth_root)
    srgb = (0.662002687 * root + 0.684122060 * fourth_root
            - 0.323583601 * eighth_root - 0.0225411470 * linear)
    color = np.rint(np.clip(srgb, 0, 1) * 255).astype(np.uint8)
    color.flags.writeable = alpha.flags.writeable = False
    return color, alpha


class PythonHDRSession(PythonWGCSession):
    @property
    def pixel_format(self):
        from ok.rotypes.Windows.Graphics.DirectX import DirectXPixelFormat
        return DirectXPixelFormat.R16G16B16A16Float

    def read_mapped_frame(self, mapinfo):
        height, width = self.last_size.Height, self.last_size.Width
        # RowPitch includes driver padding. The buffer is only valid until
        # Unmap, so return an owned BGRA array.
        buffer = np.ctypeslib.as_array(ctypes.cast(mapinfo.pData, PBYTE),
                                      (height * mapinfo.RowPitch,))
        rgba_bits = np.ndarray((height, width, 4), dtype=np.uint16,
                               buffer=buffer, strides=(mapinfo.RowPitch, 8, 2))
        color, alpha = _half_float_tables()
        bgra = np.empty((height, width, 4), dtype=np.uint8)
        for destination, source in enumerate((2, 1, 0)):
            bgra[:, :, destination] = color[rgba_bits[:, :, source]]
        bgra[:, :, 3] = alpha[rgba_bits[:, :, 3]]
        return bgra
