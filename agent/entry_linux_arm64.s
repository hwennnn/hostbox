#include "textflag.h"

DATA root<>+0(SB)/2, $"/\x00"
GLOBL root<>(SB), RODATA|NOPTR, $2

// The runtime aborts before any Go runs if fds 0 to 2 are closed and /dev/null
// is missing, so these fill the gaps with the root directory first.
TEXT ·entry(SB),NOSPLIT|NOFRAME,$0
fill:
	MOVD $-100, R0 // AT_FDCWD
	MOVD $root<>(SB), R1
	MOVD $0, R2
	MOVD $56, R8 // openat
	SVC
	CMP $2, R0
	BLS fill
	MOVD $57, R8 // close
	SVC
	JMP _rt0_arm64_linux(SB)
