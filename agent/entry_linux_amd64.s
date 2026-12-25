#include "textflag.h"

DATA root<>+0(SB)/2, $"/\x00"
GLOBL root<>(SB), RODATA|NOPTR, $2

// The runtime aborts before any Go runs if fds 0 to 2 are closed and /dev/null
// is missing, so these fill the gaps with the root directory first.
TEXT ·entry(SB),NOSPLIT|NOFRAME,$0
fill:
	MOVQ $257, AX // openat
	MOVQ $-100, DI // AT_FDCWD
	LEAQ root<>(SB), SI
	XORQ DX, DX
	SYSCALL
	CMPQ AX, $2
	JLS fill
	MOVQ AX, DI
	MOVQ $3, AX // close
	SYSCALL
	JMP _rt0_amd64_linux(SB)
