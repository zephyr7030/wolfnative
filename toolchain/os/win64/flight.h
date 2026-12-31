/* os/win64/flight.c: X2_FLIGHT records waits and wake-ups of a few frames. */
#ifndef X2_FLIGHT_H
#define X2_FLIGHT_H
#include <stdatomic.h>
#include <stdint.h>
extern _Atomic int x2_flight_state;
void x2_flight_add(char op, uint64_t h);
void x2_flight_at(char op, uint64_t h, uint64_t ns);
void x2_flight_present(int enter);
#define X2_FLIGHT(op, h) do { if (atomic_load_explicit(&x2_flight_state, memory_order_relaxed) == 1) x2_flight_add((op), (h)); } while (0)
#endif
