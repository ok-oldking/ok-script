#pragma once

// Each thread emits four packed BGR pixels. Pad the final group on each
// scanline, then skip that padding when copying the mapped buffer to NumPy.
constexpr char pack_shader[] = R"hlsl(
Texture2D<float4> source : register(t0);
RWByteAddressBuffer outputBytes : register(u0);

uint pixel(uint x, uint y) {
    float3 v = source.Load(int3(x, y, 0)).bgr;
#ifdef HDR
    // Same fixed exposure and transfer function as python_wgc._half_float_tables.
    float3 linearColor = saturate(v * 0.25);
    float3 root = sqrt(linearColor);
    float3 fourth = sqrt(root);
    v = saturate(0.662002687 * root + 0.684122060 * fourth
                 - 0.323583601 * sqrt(fourth) - 0.0225411470 * linearColor);
#endif
    uint3 c = (uint3)round(v * 255.0);
    return c.x | (c.y << 8) | (c.z << 16);
}

[numthreads(16, 16, 1)]
void main(uint3 id : SV_DispatchThreadID) {
    uint w, h;
    source.GetDimensions(w, h);
    uint x = id.x * 4;
    if (x >= w || id.y >= h) return;
    uint a = pixel(x, id.y);
    uint b = pixel(x + 1, id.y);
    uint c = pixel(x + 2, id.y);
    uint d = pixel(x + 3, id.y);
    uint offset = (id.y * ((w + 3) / 4) + id.x) * 12;
    outputBytes.Store3(offset, uint3(a | (b << 24), (b >> 8) | (c << 16), (c >> 16) | (d << 8)));
}
)hlsl";
