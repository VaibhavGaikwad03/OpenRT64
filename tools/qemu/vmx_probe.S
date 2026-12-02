/* SPDX-License-Identifier: MIT */
/* BIOS boot sector for a disposable QEMU guest. Reads CPU capability registers. */
.section .text
.code16
.global _start
_start:
	cli
	xorw %ax, %ax
	movw %ax, %ds
	movw %ax, %ss
	movw $0x7c00, %sp
	cld

	/* Report a fault if the virtual CPU advertises VMX but rejects its MSRs. */
	movw $msr_fault, (6 * 4)
	movw %ax, (6 * 4 + 2)
	movw $msr_fault, (13 * 4)
	movw %ax, (13 * 4 + 2)

	/* COM1, divisor 1, 8N1. */
	movw $0x3fb, %dx
	movb $0x80, %al
	outb %al, %dx
	movw $0x3f8, %dx
	movb $1, %al
	outb %al, %dx
	incw %dx
	xorb %al, %al
	outb %al, %dx
	movw $0x3fb, %dx
	movb $3, %al
	outb %al, %dx

	movl $1, %eax
	cpuid
	testl $(1 << 5), %ecx
	jnz vmx_present
	movw $vmx_absent_line, %si
	call puts
	jmp success

vmx_present:
	movw $vmx_present_line, %si
	call puts
	movl $0x3a, %ecx
	movw $feature_control_line, %si
	call show_msr
	movl $0x480, %ecx
	movw $basic_line, %si
	call show_msr
	movl $0x482, %ecx
	testl $(1 << 23), %edx	/* High half of IA32_VMX_BASIC, bit 55. */
	jz legacy_primary
	movl $0x48e, %ecx
legacy_primary:
	movw $primary_line, %si
	call show_msr
	testl $(1 << 31), %edx	/* Secondary processor-based controls allowed. */
	jz success
	movl $0x48b, %ecx
	movw $secondary_line, %si
	call show_msr
	testl $(1 << 1), %edx	/* EPT allowed. */
	jz success
	movl $0x48c, %ecx
	movw $ept_line, %si
	call show_msr
success:
	movl $0x20, %eax
	jmp exit_qemu
msr_fault:
	movw $fault_line, %si
	call puts
	movl $0x21, %eax
exit_qemu:
.ifdef XEN_HVM_SMOKE
	/* Keep the HVM guest live and let Xen's device model deliver BIOS IRQs. */
	sti
.else
	outl %eax, $0xf4
.endif
halt:
	hlt
	jmp halt

/* ECX is the MSR number and SI points to its label. Returns the raw EDX:EAX value. */
show_msr:
	call puts
	rdmsr
	pushl %eax
	pushl %edx
	movl %eax, %edi
	movl %edx, %ebx
	call hex32
	movl %edi, %ebx
	call hex32
	movw $newline, %si
	call puts
	popl %edx
	popl %eax
	ret

hex32:
	movb $8, %cl
hex_digit:
	roll $4, %ebx
	movb %bl, %al
	andb $15, %al
	cmpb $10, %al
	jb decimal
	addb $('a' - '0' - 10), %al
decimal:
	addb $'0', %al
	call putchar
	decb %cl
	jnz hex_digit
	ret

puts:
	lodsb
	testb %al, %al
	jz puts_done
	call putchar
	jmp puts
puts_done:
	ret

putchar:
	pushw %ax
	movw $0x3fd, %dx
uart_wait:
	inb %dx, %al
	testb $0x20, %al
	jz uart_wait
	popw %ax
	movw $0x3f8, %dx
	outb %al, %dx
	ret

vmx_absent_line:	.asciz "VMX=0\r\n"
vmx_present_line:	.asciz "VMX=1\r\n"
feature_control_line:	.asciz "FEATURE_CONTROL=0x"
basic_line:		.asciz "VMX_BASIC=0x"
primary_line:		.asciz "VMX_PRIMARY=0x"
secondary_line:		.asciz "VMX_SECONDARY=0x"
ept_line:		.asciz "VMX_EPT_VPID=0x"
fault_line:		.asciz "VMX_MSR_FAULT\r\n"
newline:		.asciz "\r\n"
.org 510
.word 0xaa55
