#include <stdio.h>
#include "mathx.h"

static int fails = 0;
#define CHECK(c) do { if (!(c)) { printf("FAIL line %d: %s\n", __LINE__, #c); fails++; } } while (0)

int main(void) {
    CHECK(sum_range(1, 5) == 15);
    CHECK(sum_range(3, 3) == 3);
    CHECK(clamp(15, 0, 10) == 10);
    CHECK(clamp(-4, 0, 10) == 0);
    return fails ? 1 : 0;
}
