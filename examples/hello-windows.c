/* Minimal Win64 console program used by `aisb demo` and the test-suite. */
#include <stdio.h>
int main(int argc, char **argv) {
    printf("hello from windows (aisb)\n");
    for (int i = 1; i < argc; i++) printf("arg[%d]=%s\n", i, argv[i]);
    return 0;
}
