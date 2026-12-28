def __getattr__(name):
    # Loaded on first use: gpu_driver_settings is Windows-only and must not be
    # imported with the package.
    if name == "is_gpu_post_processing_enabled":
        from ok.util.gpu_driver_settings import is_gpu_post_processing_enabled
        return is_gpu_post_processing_enabled
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
