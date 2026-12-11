#include "mathx.h"

/* inclusive sum of a..b */
int sum_range(int a, int b) {
    int s = 0;
    for (int i = a; i <= b; i++) s += i;
    return s;
}

int clamp(int v, int lo, int hi) {
    if (v < lo) return lo;
    if (v > hi) return hi;
    return v;
}
