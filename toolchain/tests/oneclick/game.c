#define COBJMACROS
#include <windows.h>
#include <d3d11.h>
#include "shader_dxbc.h"
__declspec(dllimport) int helper_add(int, int);
int main(void)
{
    WNDCLASSEXW wc = {0}; wc.cbSize = sizeof wc; wc.lpfnWndProc = DefWindowProcW; wc.hInstance = GetModuleHandleW(0); wc.lpszClassName = L"g"; RegisterClassExW(&wc);
    HWND w = CreateWindowExW(0, L"g", L"g", WS_OVERLAPPEDWINDOW | WS_VISIBLE, 0, 0, 1280, 720, 0, 0, wc.hInstance, 0);
    DXGI_SWAP_CHAIN_DESC sd = {0};
    sd.BufferDesc.Width = 1280; sd.BufferDesc.Height = 720; sd.BufferDesc.Format = DXGI_FORMAT_R8G8B8A8_UNORM; sd.SampleDesc.Count = 1;
    sd.BufferUsage = DXGI_USAGE_RENDER_TARGET_OUTPUT; sd.BufferCount = 1; sd.OutputWindow = w; sd.Windowed = TRUE;
    ID3D11Device *dev = 0; ID3D11DeviceContext *ctx = 0; IDXGISwapChain *sc = 0; ID3D11VertexShader *vs = 0; ID3D11PixelShader *ps = 0;
    ID3D11Texture2D *bb = 0; ID3D11RenderTargetView *rtv = 0; D3D_FEATURE_LEVEL level;
    IDXGIDevice *dd = 0; IDXGIAdapter *ad = 0; IDXGIFactory *f = 0;
    if (FAILED(D3D11CreateDevice(0, D3D_DRIVER_TYPE_HARDWARE, 0, 0, 0, 0, D3D11_SDK_VERSION, &dev, &level, &ctx))) return 1;
    if (FAILED(ID3D11Device_QueryInterface(dev, &IID_IDXGIDevice, (void **)&dd))) return 6;
    if (FAILED(IDXGIDevice_GetAdapter(dd, &ad))) return 7;
    if (FAILED(IDXGIAdapter_GetParent(ad, &IID_IDXGIFactory, (void **)&f))) return 8;
    if (FAILED(IDXGIFactory_CreateSwapChain(f, (IUnknown *)dev, &sd, &sc))) return 9;
    if (FAILED(ID3D11Device_CreateVertexShader(dev, vs_dxbc, sizeof vs_dxbc, 0, &vs))) return 2;
    if (FAILED(ID3D11Device_CreatePixelShader(dev, ps_dxbc, sizeof ps_dxbc, 0, &ps))) return 3;
    if (FAILED(IDXGISwapChain_GetBuffer(sc, 0, &IID_ID3D11Texture2D, (void **)&bb))) return 4;
    if (FAILED(ID3D11Device_CreateRenderTargetView(dev, (ID3D11Resource *)bb, 0, &rtv))) return 5;
    for (int i = 0; i < 36000; i++) {
        MSG m; while (PeekMessageW(&m, 0, 0, 0, PM_REMOVE)) DispatchMessageW(&m);
        float g = (i / 300 % 2) ? 0.9f : 0.15f, color[4] = { g, g, g, 1 };
        ID3D11DeviceContext_OMSetRenderTargets(ctx, 1, &rtv, 0);
        ID3D11DeviceContext_ClearRenderTargetView(ctx, rtv, color);
        IDXGISwapChain_Present(sc, 1, 0);
        Sleep(helper_add(6, 10));
    }
    return helper_add(20, 22);
}
