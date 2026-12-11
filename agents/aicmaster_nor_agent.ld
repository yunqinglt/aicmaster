ENTRY(service)
SECTIONS {
    . = SERVICE_BASE;
    .text : { *(.text.entry) *(.text*) *(.rodata*) }
    .data : { *(.sdata*) *(.data*) }
    .bss : { *(.sbss*) *(.bss*) *(COMMON) }
    /DISCARD/ : { *(.comment*) *(.riscv.attributes*) *(.eh_frame*) }
}
ASSERT(SIZEOF(.bss) == 0, "SRAM service cannot assume zeroed memory")
ASSERT(. <= SERVICE_LIMIT, "SRAM service overlaps its mailbox")
