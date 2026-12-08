/*
 * Toolchain compatibility for Contiki-NG cc26x0-cc13x0 + TSCH with GCC 10.3.
 *
 * libgcc's 64-bit division helpers carry ARM exception-index entries that
 * reference the EABI personality routines. Linking those routines drags in
 * the C++ unwinder, abort() and _exit(), which the cc26xx linker script and
 * runtime do not provide. This firmware is plain C and never unwinds, so
 * empty routines are sufficient and keep the unwinder out of the image.
 *
 * SPDX-License-Identifier: BSD-3-Clause
 */
void __aeabi_unwind_cpp_pr0(void);
void __aeabi_unwind_cpp_pr1(void);
void __aeabi_unwind_cpp_pr2(void);

void __aeabi_unwind_cpp_pr0(void) { }
void __aeabi_unwind_cpp_pr1(void) { }
void __aeabi_unwind_cpp_pr2(void) { }
