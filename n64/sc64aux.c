#include <libdragon.h>

#include "sc64aux.h"

/* --- SC64 registers (docs/01_memory_map.md) --------------------------- */

#define SC64_SCR  0x1FFF0000u
#define SC64_IRQ  0x1FFF0014u
#define SC64_AUX  0x1FFF0018u

#define SCR_AUX_IRQ_PENDING (1u << 23)
#define IRQ_AUX_CLEAR       (1u << 28)
#define IRQ_AUX_IRQ_ENABLE  (1u << 8)

/* --- N64 hardware registers -------------------------------------------
 * Prefixed to avoid colliding with libdragon's own VI/PI/AI/SP macros.
 * Addresses per the standard N64 memory map.
 * ------------------------------------------------------------------- */

#define AUX_SP_STATUS   ((volatile uint32_t *) 0xA4040010)
#define AUX_SP_DMA_BUSY ((volatile uint32_t *) 0xA4040018)
#define AUX_SP_SET_HALT 0x00000002u

#define AUX_PI_STATUS   ((volatile uint32_t *) 0xA4600010)
#define AUX_PI_DOM1_LAT ((volatile uint32_t *) 0xA4600014)
#define AUX_PI_DOM1_PWD ((volatile uint32_t *) 0xA4600018)
#define AUX_PI_DOM1_PGS ((volatile uint32_t *) 0xA460001C)
#define AUX_PI_DOM1_RLS ((volatile uint32_t *) 0xA4600020)
#define AUX_PI_RESET    0x00000001u
#define AUX_PI_CLR_INTR 0x00000002u

#define AUX_VI_V_INTR   ((volatile uint32_t *) 0xA440000C)
#define AUX_AI_LEN      ((volatile uint32_t *) 0xA4500004)

#define SP_DMEM_BASE 0xA4000000u
#define ROM_BASE     0x10000000u

/* IPL3 lives at ROM offset 0x40 and is loaded into DMEM at the same offset;
 * IPL2 leaves the CPU with t1=0, t2=0x40, t3=0xA4000040, ra=0xA4001550.
 * (Register contract per libdragon's boot_trampoline.S.) */
#define IPL3_ENTRY   0xA4000040u
#define IPL3_RA_NTSC 0xA4001550u
#define IPL3_RA_PAL  0xA4001554u

/* IPL3 reads the first 0x1000 bytes of ROM out of DMEM. */
#define IPL3_COPY_START_WORD 16     /* 0x40 / 4 */
#define IPL3_COPY_END_WORD   1024   /* 0x1000 / 4 */

#define BOOT_RESET_TYPE_NMI 1

static sc64aux_halt_fn halt_cb;
static int             halted;
static uint8_t         cic_seed = 0x3F;

void sc64aux_init(sc64aux_halt_fn on_halt)
{
    halt_cb = on_halt;
    halted = 0;

    /* Enable the "AUX not empty" source. We poll SCR rather than installing a
     * cart interrupt handler, but the source still has to be enabled. */
    io_write(SC64_IRQ, IRQ_AUX_IRQ_ENABLE);
}

void sc64aux_set_cic_seed(uint8_t seed)
{
    cic_seed = seed;
}

int sc64aux_halted(void)
{
    return halted;
}

uint32_t sc64aux_poll(void)
{
    if (!(io_read(SC64_SCR) & SCR_AUX_IRQ_PENDING))
        return 0;

    uint32_t message = io_read(SC64_AUX);
    io_write(SC64_IRQ, IRQ_AUX_CLEAR);

    switch (message) {
    case SC64_AUX_HALT:
        halted = 1;
        if (halt_cb)
            halt_cb();
        io_write(SC64_AUX, message);      /* acknowledge */
        break;

    case SC64_AUX_REBOOT:
        io_write(SC64_AUX, message);      /* acknowledge before we go */
        sc64aux_reboot();
        break;                            /* not reached */

    case SC64_AUX_PING:
    default:
        io_write(SC64_AUX, message);
        break;
    }

    return message;
}

/* ----------------------------------------------------------------------
 * Soft reboot.
 *
 * Reloads IPL3 out of ROM into DMEM and re-enters it, which restarts whatever
 * the cart is now serving -- the newly uploaded ROM.
 *
 * We declare reset_type = NMI so IPL3 skips RDRAM re-initialisation. That is
 * what makes this tractable: with RDRAM left intact, the final hand-off can run
 * from ordinary RAM instead of needing to be staged into IMEM first.
 * ------------------------------------------------------------------- */
void sc64aux_reboot(void)
{
    disable_interrupts();

    /* Stop the RSP so nothing writes DMEM underneath us. */
    *AUX_SP_STATUS = AUX_SP_SET_HALT;
    while (*AUX_SP_DMA_BUSY)
        ;

    /* Silence video interrupts and audio DMA. */
    *AUX_VI_V_INTR = 0x3FF;
    *AUX_AI_LEN = 0;

    /* Reset the PI, then adopt the timing the ROM header asks for. */
    *AUX_PI_STATUS = AUX_PI_RESET | AUX_PI_CLR_INTR;

    uint32_t pi_config = io_read(ROM_BASE);
    *AUX_PI_DOM1_LAT = pi_config & 0xFF;
    *AUX_PI_DOM1_PWD = (pi_config >> 8) & 0xFF;
    *AUX_PI_DOM1_PGS = (pi_config >> 16) & 0x0F;
    *AUX_PI_DOM1_RLS = (pi_config >> 20) & 0x03;

    /* Copy ROM[0x40 .. 0x1000) into DMEM one word at a time. Word-at-a-time
     * PI reads are slow but need no DMA engine, which we have just stopped. */
    volatile uint32_t *dmem = (volatile uint32_t *) SP_DMEM_BASE;
    for (int i = IPL3_COPY_START_WORD; i < IPL3_COPY_END_WORD; i++)
        dmem[i] = io_read(ROM_BASE + (uint32_t) i * 4);

    /* Rebuild the register state IPL3 expects, then jump to it. Pinned
     * register variables keep the compiler from reusing s3-s7 underneath us. */
    register uint32_t boot_device asm("s3") = 0;                      /* cart */
    register uint32_t tv_type     asm("s4") = (get_tv_type() == TV_PAL)  ? 0
                                            : (get_tv_type() == TV_MPAL) ? 2
                                                                         : 1;
    register uint32_t reset_type  asm("s5") = BOOT_RESET_TYPE_NMI;
    register uint32_t seed        asm("s6") = cic_seed;
    register uint32_t version     asm("s7") = (get_tv_type() == TV_PAL)  ? 6
                                            : (get_tv_type() == TV_MPAL) ? 4
                                                                         : 1;

    uint32_t ra = (get_tv_type() == TV_PAL) ? IPL3_RA_PAL : IPL3_RA_NTSC;

    asm volatile(
        "move  $t1, $zero      \n"
        "li    $t2, 0x40       \n"
        "move  $ra, %[ra]      \n"
        "li    $t3, %[entry]   \n"
        "jr    $t3             \n"
        "nop                   \n"
        :
        : [ra] "r"(ra), [entry] "i"(IPL3_ENTRY),
          "r"(boot_device), "r"(tv_type), "r"(reset_type),
          "r"(seed), "r"(version)
        : "t1", "t2", "t3", "ra", "memory");

    __builtin_unreachable();
}
