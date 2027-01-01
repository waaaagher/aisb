/* Minimal Win64 GUI program: shows a message box (used to test the virtual display loop). */
#include <windows.h>
int WINAPI WinMain(HINSTANCE h, HINSTANCE p, LPSTR cmd, int show) {
    (void)h; (void)p; (void)cmd; (void)show;
    MessageBoxA(NULL, "Hello from an aisb Windows GUI app!", "aisb demo", MB_OK | MB_ICONINFORMATION);
    return 0;
}
