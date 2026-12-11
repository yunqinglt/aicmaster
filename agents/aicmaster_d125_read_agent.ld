ENTRY(service)
SECTIONS {
 . = 0x30043100;
 .text : { *(.text.entry) *(.text*) *(.rodata*) }
 .data : { *(.data*) }
 .bss : { *(.bss*) *(COMMON) }
 /DISCARD/ : { *(.comment*) *(.riscv.attributes*) *(.eh_frame*) }
}
ASSERT(. < 0x30043d00, "read service overlaps mailbox")
