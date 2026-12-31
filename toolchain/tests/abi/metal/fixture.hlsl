float4 VSMain(uint id : SV_VertexID) : SV_Position   /* apex up, clockwise */
{
    return float4(id==0?float2(0,1):id==1?float2(1,-1):float2(-1,-1),0,1);
}
float4 PSMain() : SV_Target { return float4(1,0,0,1); }
float4 FullscreenVS(uint id : SV_VertexID) : SV_Position
{
    return float4(id==1?-1:id==2?3:-1,id==1?3:-1,0,1);
}

cbuffer VertexConstants : register(b3) { float4 vertex_scale; };
cbuffer PixelConstants : register(b7) { float4 pixel_scale; };
Texture2D<float4> image : register(t5);
SamplerState image_sampler : register(s2);
struct BoundOutput { float4 position : SV_Position; float2 uv : TEXCOORD1; };
BoundOutput BoundVS(float2 position : POSITION, float2 uv : TEXCOORD1)
{
    BoundOutput o; o.position=float4(position*vertex_scale.xy,0,1); o.uv=uv; return o;
}
/* Minimum precision makes the 5.1 compiler write the newer ISG1 signature. */
BoundOutput BoundMinVS(min16float2 position : POSITION, min16float2 uv : TEXCOORD1)
{
    BoundOutput o; o.position=float4(position*vertex_scale.xy,0,1); o.uv=uv; return o;
}
float4 BoundPS(BoundOutput input) : SV_Target { return image.Sample(image_sampler,input.uv)*pixel_scale; }

TextureCube<float4> cube : register(t9);
float4 CubePS() : SV_Target { return cube.SampleLevel(image_sampler,float3(1,0,0),0); }
Texture3D<float4> volume : register(t11);
float4 VolumePS() : SV_Target { return volume.SampleLevel(image_sampler,float3(0.25,0.25,0.75),0); }
Texture2DMS<float4> multisample : register(t13);
float4 MultisamplePS() : SV_Target { return multisample.Load(int2(0,0),1); }

Texture2D<float4> null_image : register(t20);
Texture2DArray<uint4> null_layers : register(t21);
Texture3D<float4> null_volume : register(t22);
TextureCube<float4> null_cube : register(t23);
float4 NullPS() : SV_Target
{
    return null_image.Load(int3(0,0,0))+float4(null_layers.Load(int4(0,0,0,0)))+null_volume.Load(int4(0,0,0,0))+
           null_cube.SampleLevel(image_sampler,float3(1,0,0),0)+float4(0,128.0/255.0,0,0);
}
cbuffer NullConstants : register(b12) { float4 null_value; };
Texture2D<float4> ramp_image : register(t24);
SamplerState null_sampler : register(s5);
float4 NullStatePS() : SV_Target
{
    return float4(ramp_image.SampleLevel(null_sampler,float2(0.375,0.5),0).r,null_value.x+128.0/255.0,null_value.y,null_value.w);
}
struct VaryingOutput { float4 position : SV_Position; float2 a : TEXCOORD0; float b : TEXCOORD1; float4 c : TEXCOORD2; };
VaryingOutput VaryingVS(uint id : SV_VertexID)
{
    VaryingOutput result; result.position=FullscreenVS(id);
    result.a=float2(64.0/255.0,128.0/255.0); result.b=192.0/255.0; result.c=float4(1,0.5,0.25,0); return result;
}
struct VaryingInput { float4 position : SV_Position; float2 a : TEXCOORD0; float b : TEXCOORD1; float2 c : TEXCOORD2; };
float4 VaryingPS(VaryingInput input) : SV_Target { return float4(input.a,input.b,input.c.x); }

struct DualOutput { float4 color : SV_Target0; float4 factor : SV_Target1; };
DualOutput DualPS() { DualOutput o; o.color=float4(0,1,0,1); o.factor=float4(1,0.5,0,0.5); return o; }

float4 BiasVS(uint id : SV_VertexID) : SV_Position { float4 p=FullscreenVS(id); p.z=0.5; return p; }
float4 BiasPS() : SV_Target { return float4(0,1,0,1); }

struct MrtOutput { float4 a : SV_Target0; float4 b : SV_Target1; float4 c : SV_Target2; };
MrtOutput MrtPS() { MrtOutput o; o.a=float4(1,0,0,1); o.b=float4(1,1,1,1); o.c=float4(0,0,1,1); return o; }
