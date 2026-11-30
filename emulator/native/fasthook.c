/* Native per-instruction hook for the Cobalite emulator: the same logic as UnicornCPU._code and
 * UnicornCPU._skip_delay in emulator/cpu.py, without a Python call per instruction. Keep the two in step;
 * emulator/tests/test_native.py runs both and compares every counter, register and stop.
 * Built on demand by emulator/native/__init__.py against the Unicorn library the Python binding loaded. */
#include <math.h>
#include <stdint.h>
#include <string.h>
#include <unicorn/unicorn.h>

#define TRACE_MAX 64
#define LOOPS_MAX 8

typedef struct {
    uint64_t count;
    uint64_t halt_at;
    uint64_t delay_skipped;
    int64_t delay_extra;
    double delay_cycles;
    double delay_frac;
    uint32_t pc, bus_pc;
    uint32_t stop_requested_at, last_hooked;
    uint32_t sram_base;
    uint32_t seen_addr, seen_n;
    uint32_t trace[TRACE_MAX];
    uint32_t trace_len, trace_pos, trace_used;
    uint32_t loops[LOOPS_MAX];
    uint32_t loop_count;
    uint8_t has_halt, stop_requested, has_last, halt_hit, delay_in_ram, seen_valid;
} hook_state;

static const uint8_t DELAY_LOOP[8] = {0xbf, 0xf3, 0x5f, 0x8f, 0x01, 0x38, 0xfb, 0xd1};

static inline void trace_push(hook_state *s, uint32_t address) {
    if (!s->trace_len) return;
    s->trace[s->trace_pos] = address;
    s->trace_pos = (s->trace_pos + 1) % s->trace_len;
    if (s->trace_used < s->trace_len) s->trace_used++;
}

/* CPython's float floor division (floatobject.c float_floor_div), so both hooks round identically. */
static double py_floordiv(double vx, double wx) {
    double mod = fmod(vx, wx), div = (vx - mod) / wx, floordiv;
    if (mod) {
        if ((wx < 0) != (mod < 0)) div -= 1.0;
    }
    if (div) {
        floordiv = floor(div);
        if (div - floordiv > 0.5) floordiv += 1.0;
    } else {
        floordiv = copysign(0.0, vx / wx);
    }
    return floordiv;
}

static void skip_delay(uc_engine *uc, hook_state *s, uint64_t address) {
    uint8_t code[8];
    uint32_t n;
    if (uc_mem_read(uc, address, code, 8) != UC_ERR_OK || memcmp(code, DELAY_LOOP, 8)) return;
    uc_reg_read(uc, UC_ARM_REG_R0, &n);
    if (n < 1 || (s->seen_valid && s->seen_addr == (uint32_t)address && s->seen_n == n)) return;
    double c = s->delay_cycles;
    int64_t room = (int64_t)n - 1;
    if (s->has_halt) {
        double q = py_floordiv((double)((int64_t)s->halt_at - (int64_t)s->count - 1) - c, c);
        int64_t fit = (int64_t)q;
        if (fit < room) room = fit;
        if (room < 0) room = 0;
    }
    s->delay_frac += (c - 3) + (double)room * c;
    int64_t whole = (int64_t)s->delay_frac;
    s->delay_frac -= (double)whole;
    if (room) {
        uint32_t left = n - (uint32_t)room;
        uc_reg_write(uc, UC_ARM_REG_R0, &left);
    }
    s->count += (uint64_t)whole;
    s->delay_skipped += 3 * (uint64_t)room;
    s->delay_extra += whole - 3 * room;
    s->seen_valid = 1;
    s->seen_addr = (uint32_t)address;
    s->seen_n = n - (uint32_t)room;
}

static void code_hook(uc_engine *uc, uint64_t address, uint32_t size, void *user) {
    hook_state *s = (hook_state *)user;
    (void)size;
    if (s->stop_requested) {
        /* A stop was asked for inside a Thumb IT block, where Unicorn ignores it: keep asking. */
        s->count++;
        s->bus_pc = s->last_hooked = (uint32_t)address;
        s->has_last = 1;
        trace_push(s, (uint32_t)address);
        uc_emu_stop(uc);
        return;
    }
    if (address >= s->sram_base && s->delay_in_ram) {
        skip_delay(uc, s, address);
    } else if (s->loop_count) {
        for (uint32_t i = 0; i < s->loop_count; i++)
            if (s->loops[i] == (uint32_t)address) { skip_delay(uc, s, address); break; }
    }
    if (s->has_halt && s->count >= s->halt_at) {
        s->pc = s->bus_pc = (uint32_t)address;
        s->halt_hit = 1;
        s->stop_requested = 1;
        s->stop_requested_at = (uint32_t)address;
        uc_emu_stop(uc);
        return;
    }
    s->count++;
    s->pc = s->bus_pc = (uint32_t)address;
    trace_push(s, (uint32_t)address);
}

int fasthook_install(uc_engine *uc, hook_state *s) {
    uc_hook hh;
    return (int)uc_hook_add(uc, &hh, UC_HOOK_CODE, code_hook, s, (uint64_t)1, (uint64_t)0);
}

unsigned fasthook_state_size(void) { return (unsigned)sizeof(hook_state); }
