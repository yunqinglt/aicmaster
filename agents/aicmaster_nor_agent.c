/* Standalone SPI NOR service. Runs from SRAM and returns to the BootROM. */
#include <stdint.h>

#define REG(address) (*(volatile uint32_t *)(uintptr_t)(address))
#define MAGIC 0x4149434eU
#define DONE 0x454e4f44U
#define ARM 0x57524954U
#define RESET_ARM 0x52535421U
#define PAGE 256U
#define WINDOW 1024U

#if defined(SOC_D125)
#define SPI 0x10400000U
#define CLOCK 0x18020460U
#define MAILBOX 0x30043d00U
#define CAPACITY 0x800000U
#define ERASE 4096U
#define ERASE_CMD 0x20
#define JEDEC 0x1720c2U
#else
#define SPI 0x10410000U
#define CLOCK 0x18020464U
#define MAILBOX 0x114000U
#define CAPACITY 0x2000000U
#define ERASE 65536U
#define ERASE_CMD 0xd8
#define JEDEC 0x1940efU
#endif
#define PLL 0x18020020U
#define DATA ((volatile uint8_t *)(MAILBOX + 0x100U))

enum { PROBE = 1, READ, PROGRAM, ERASE_BLOCK, RESET };
struct mailbox {
    uint32_t magic, op, address, length, sequence, done;
    int32_t result;
    uint32_t jedec, arm;
};

static const uint32_t spi_registers[] = {4, 8, 12, 16, 24, 32, 36, 48, 52, 56, 64};
#if defined(SOC_D125)
static const uint32_t pins[] = {0x10700184, 0x10700188, 0x10700190, 0x10700194};
static const uint32_t mux[] = {0x322, 0x322, 0x22, 0x22};
#else
static const uint32_t pins[] = {
    0x187001a0, 0x187001a4, 0x187001a8, 0x187001ac,
    0x187003a0, 0x187003a4, 0x187003a8, 0x187003ac, 0x187003b0, 0x187003b4
};
static const uint32_t mux[] = {0, 0, 0, 0, 0x34, 0x34, 0x34, 0x34, 0x34, 0x34};
#endif
#define COUNT(array) (sizeof(array) / sizeof((array)[0]))

static int transfer(const uint8_t *tx, unsigned nt, volatile uint8_t *rx, unsigned nr)
{
    unsigned sent = 0, got = 0, limit = 4000000;
    REG(SPI + 0x10) = 0;
    REG(SPI + 0x14) = 0xffffffff;
    REG(SPI + 0x18) = 0x80008000;
    REG(SPI + 0x30) = nt + nr;
    REG(SPI + 0x34) = nt;
    REG(SPI + 0x38) = nt;
    REG(SPI + 8) = 0x80000184;
    while (sent < nt || got < nr) {
        uint32_t fifo = REG(SPI + 0x1c);
        if (sent < nt && ((fifo >> 16) & 0xff) < 64)
            *(volatile uint8_t *)(SPI + 0x200) = tx[sent++];
        if (got < nr && (fifo & 0xff))
            rx[got++] = *(volatile uint8_t *)(SPI + 0x300);
        if ((REG(SPI + 0x14) & 0xf00) || !--limit)
            return -3;
    }
    while (!(REG(SPI + 0x14) & 0x1000)) {
        if (!--limit)
            return -4;
    }
    return 0;
}

static int opcode(uint8_t value)
{
    return transfer(&value, 1, 0, 0);
}

static int read_status(uint8_t command, uint8_t *value)
{
    return transfer(&command, 1, value, 1);
}

static int wait_ready(uint8_t *value)
{
    for (unsigned retry = 0; retry < 120000; ++retry) {
        int result = read_status(5, value);
        if (result || !(*value & 1))
            return result;
    }
    return -5;
}

static int enable_write(void)
{
    uint8_t status;
    int result = opcode(6);
    if (!result)
        result = read_status(5, &status);
    return result ? result : (status & 2 ? 0 : -6);
}

static unsigned address_command(uint8_t *command, uint8_t value, uint32_t address)
{
    unsigned offset = 0;
    command[offset++] = value;
#if !defined(SOC_D125)
    command[offset++] = address >> 24;
#endif
    command[offset++] = address >> 16;
    command[offset++] = address >> 8;
    command[offset++] = address;
    return offset;
}

static int mutate(uint32_t op, uint32_t address, uint32_t length)
{
    uint8_t status, command[5 + PAGE];
    int result = wait_ready(&status);
    if (result || (status & 0x7c))
        return result ? result : -7;
#if !defined(SOC_D125)
    result = read_status(0x35, &status);
    if (result || (status & 0x40))
        return result ? result : -7;
    result = opcode(0xb7);
#endif
    for (unsigned offset = 0; !result && offset < length; offset += PAGE) {
        unsigned count = address_command(command, op == PROGRAM ? 0x02 : ERASE_CMD, address + offset);
        if (op == PROGRAM) {
            unsigned nonblank = 0;
            for (unsigned i = 0; i < PAGE; ++i) {
                uint8_t byte = DATA[offset + i];
                nonblank |= byte ^ 0xff;
                command[count + i] = byte;
            }
            if (!nonblank)
                continue;
            count += PAGE;
        }
        result = enable_write();
        if (!result)
            result = transfer(command, count, 0, 0);
        if (!result)
            result = wait_ready(&status);
        if (!result && (status & 2))
            result = -8;
        if (op == ERASE_BLOCK)
            break;
    }
#if !defined(SOC_D125)
    int cleanup = opcode(0xe9);
    if (!cleanup)
        cleanup = enable_write();
    if (!cleanup) {
        command[0] = 0xc5;
        command[1] = 0;
        cleanup = transfer(command, 2, 0, 0);
    }
    if (!result)
        result = cleanup;
#endif
    int disable = opcode(4);
    return result ? result : disable;
}

static int reset_chip(void)
{
#if defined(SOC_D125)
    /* D125 CMU FORCE_RST resets the whole chip. */
    REG(0x18020de0U) = 0xfedcba98U;
#else
    /* D211 WDOG V1.0: release reset and enable the two clocks. */
    const uint32_t clock_mask = (1U << 13) | (1U << 12) | (1U << 8);
    uint32_t clock = REG(0x1802020cU);
    if ((clock & clock_mask) != clock_mask)
        REG(0x1802020cU) = clock | clock_mask;
    __asm__ volatile("fence iorw,iorw" ::: "memory");
    if ((REG(0x1802020cU) & clock_mask) != clock_mask)
        return -11;
    /* Respect an active or protected watchdog and use configuration 0. */
    if (REG(0x19000000U) & 0x3f000001U)
        return -12;
    REG(0x19000008U) = 0;
    REG(0x19000040U) = 0;
    REG(0x19000044U) = 0;
    REG(0x19000048U) = 32; /* About 1 ms at the watchdog clock rate. */
    REG(0x190000e8U) = 0xa1c55555U;
    REG(0x190000e8U) = 0xa1caaaaaU;
    REG(0x19000000U) = 1;
#endif
    __asm__ volatile("fence iorw,iorw" ::: "memory");
    return 0;
}

__attribute__((section(".text.entry"))) int service(void)
{
    volatile struct mailbox *box = (void *)MAILBOX;
    if (box->magic != MAGIC)
        return 0;
    uint32_t op = box->op, address = box->address, length = box->length, arm = box->arm;
    box->done = 0;
    box->arm = 0;
    box->jedec = 0;
    int result = -2;
    if (op == RESET) {
        if (!address && !length && arm == RESET_ARM)
            result = reset_chip();
        goto done;
    }
    if (op < PROBE || op > ERASE_BLOCK || address >= CAPACITY || !length || length > CAPACITY - address
        || (op == PROBE && (address || length != 256))
        || (op == READ && length > WINDOW)
        || (op >= PROGRAM && arm != ARM)
        || (op == PROGRAM && ((address | length) % PAGE || length > WINDOW))
        || (op == ERASE_BLOCK && (address % ERASE || length != ERASE)))
        goto done;

    uint32_t clock = REG(CLOCK), pll = REG(PLL);
    uint32_t saved[COUNT(spi_registers)], pin_values[COUNT(pins)];
    uint8_t command[5] = {0x9f}, id[3] = {0};
    REG(PLL) = (pll | 0x40000) & ~0x100000;
#if defined(SOC_D125)
    REG(CLOCK) = (clock | 0x01630000) & ~0x1000;
#else
    /* D211 CLK_QSPI1: release reset and enable both the bus and module
     * clocks before accessing the controller. PLL_FRA0 is at 24 MHz here.
     */
    REG(CLOCK) = (clock & ~0x1fU) | (1U << 13) | (1U << 12) | (1U << 8);
    __asm__ volatile("fence iorw,iorw" ::: "memory");
#endif
    for (unsigned i = 0; i < COUNT(spi_registers); ++i)
        saved[i] = REG(SPI + spi_registers[i]);
    for (unsigned i = 0; i < COUNT(pins); ++i) {
        pin_values[i] = REG(pins[i]);
        REG(pins[i]) = mux[i];
    }
    REG(SPI + 4) = 0x80000083;
    unsigned reset = 10000;
    while ((REG(SPI + 4) & 0x80000000) && --reset) {}
    if (!reset) {
        result = -9;
        goto restore;
    }
    REG(SPI + 4) = 0x83;
    REG(SPI + 8) = 0x184;
    REG(SPI + 0x24) = 0x1002;
    result = transfer(command, 1, id, sizeof(id));
    box->jedec = id[0] | ((uint32_t)id[1] << 8) | ((uint32_t)id[2] << 16);
    if (!result && box->jedec != JEDEC)
        result = -10;
    if (result)
        goto restore;
    if (op == PROBE) {
        command[0] = 0x5a;
        command[4] = 0xff;
        result = transfer(command, 5, DATA, 256);
    } else if (op == READ) {
        unsigned count = address_command(command,
#if defined(SOC_D125)
                                         0x03,
#else
                                         0x13,
#endif
                                         address);
        result = transfer(command, count, DATA, length);
    } else {
        result = mutate(op, address, length);
    }
restore:
    REG(SPI + 8) = 0x184;
    REG(SPI + 0x18) = 0x80008000;
    REG(SPI + 0x14) = 0xffffffff;
    for (unsigned i = 0; i < COUNT(spi_registers); ++i)
        REG(SPI + spi_registers[i]) = saved[i] & 0x7fffffff;
    for (unsigned i = 0; i < COUNT(pins); ++i)
        REG(pins[i]) = pin_values[i];
    REG(CLOCK) = clock;
    REG(PLL) = pll;
done:
    box->result = result;
    __asm__ volatile("fence rw,rw" ::: "memory");
    box->done = box->sequence ^ DONE;
    return 0;
}
