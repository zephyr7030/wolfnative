/* Fullscreen blit used by the Metal presenter when the drawable and the
 * guest backbuffer use different pixel formats. */
#include <metal_stdlib>
using namespace metal;

struct x2_present_out {
    float4 position [[position]];
    float2 uv;
};

vertex x2_present_out x2_present_vs(uint vid [[vertex_id]])
{
    float2 p = float2((vid << 1) & 2, vid & 2);
    x2_present_out o;
    o.position = float4(p * float2(2.0, -2.0) + float2(-1.0, 1.0), 0.0, 1.0);
    o.uv = p;
    return o;
}

fragment float4 x2_present_ps(x2_present_out in [[stage_in]],
                              texture2d<float> source [[texture(0)]])
{
    constexpr sampler s(coord::normalized, filter::nearest, address::clamp_to_edge);
    return source.sample(s, in.uv);
}

/* The step that puts a finished image on screen: scales it to the drawable and sets the notice (host/notice.txt) into it, light on
 * dark and dark on light.  notice: red is the text's coverage, green is 1 everywhere and weighs the image.
 * place: image size in points, then points -> tile coordinates. */
fragment float4 x2_show_ps(x2_present_out in [[stage_in]],
                           texture2d<float> source [[texture(0)]],
                           texture2d<float> notice [[texture(1)]],
                           constant float4 &place [[buffer(0)]])
{
    constexpr sampler s(coord::normalized, filter::nearest, address::clamp_to_edge);
    constexpr sampler tiles(coord::normalized, filter::linear, mip_filter::linear, address::repeat);
    float2 p = in.uv * place.xy;
    float2 n = notice.sample(tiles, float2(0.9613 * p.x - 0.2756 * p.y, 0.2756 * p.x + 0.9613 * p.y) * place.zw).rg;   /* 16 degrees */
    float4 c = source.sample(s, in.uv);
    float ink = dot(c.rgb, float3(0.2126, 0.7152, 0.0722)) > 0.5 ? 0.0 : 0.92;
    return float4(mix(c.rgb, float3(ink), 0.11 * n.r) * n.g, c.a);
}

/* A UI layer whose alpha holds what is left of the scene behind it (blended
 * with ONE, INV_SRC_ALPHA and alpha ZERO, INV_SRC_ALPHA) -> opacity. */
fragment float4 x2_ui_opacity_ps(x2_present_out in [[stage_in]],
                                 texture2d<float> source [[texture(0)]])
{
    float4 c = source.read(uint2(in.position.xy));
    return float4(c.rgb, 1.0 - c.a);
}

/* The real frame where the UI covers it (texture 0 as above, the smallest
 * alpha within 2 pixels, so that soft edges go with it), alpha is how much. */
/* Puts the UI back over an interpolated frame made without it.  The frame is
 * scene * left + ui, so with the same frame without UI (clean) the UI's part
 * is frame - clean * left, whatever drew it. */
fragment float4 x2_ui_restore_ps(x2_present_out in [[stage_in]],
                                 float4 made [[color(0)]],
                                 texture2d<float> ui [[texture(0)]],
                                 texture2d<float> frame [[texture(1)]],
                                 texture2d<float> clean [[texture(2)]])
{
    uint2 at = uint2(in.position.xy);
    return float4(saturate(frame.read(at).rgb + saturate(ui.read(at).a) * (made.rgb - clean.read(at).rgb)), made.a);
}
fragment float4 x2_ui_over_ps(x2_present_out in [[stage_in]],
                              texture2d<float> ui [[texture(0)]],
                              texture2d<float> frame [[texture(1)]])
{
    int2 at = int2(in.position.xy), last = int2(ui.get_width(), ui.get_height()) - 1;
    float left = 1.0;
    for (int y = -2; y <= 2; y += 2)
        for (int x = -2; x <= 2; x += 2)
            left = min(left, ui.read(uint2(clamp(at + int2(x, y), int2(0), last))).a);
    return float4(frame.read(uint2(at)).rgb, saturate((1.0 - left) * 8.0));
}
