; The frame every case runs in (tests/snes/run.py puts the case after it, and the header and vectors after the
; case): the reset into native mode, a cleared work RAM, then a loop that waits for the NMI and calls the case's
; case_frame once a frame. The NMI counts frames, calls case_nmi and writes the case's checksum (STATE, a word) to
; the backdrop's colour, so the picture follows the case's state as well as the work RAM does.
;
; A case defines case_init, case_frame and case_nmi, each called by JSR from bank $00 with A 8 bits, X and Y 16
; bits, DB and D zero, and returning so. "; vector NAME = LABEL" in the case points a vector elsewhere (native:
; cop brk abort nmi irq; emulation: ecop eabort enmi reset eirq).

FLAG        equ $0000           ; set by the NMI, cleared by the loop
FRAMES      equ $0002           ; frames counted by the NMI (a word)
STATE       equ $0004           ; the case's checksum (a word)
WORK        equ $0100           ; the case's own work RAM from here, up to $1EFF ($1F00-$1FFF: the stack)
STACK_TOP   equ $1FFF

        org $8000
reset:
        sei
        clc
        xce
        rep #$38
        .a16
        .i16
        ldx #STACK_TOP
        txs
        lda #$0000
        tcd
        ldx #$0000
.clear: stz $0000,x
        inx
        inx
        cpx #$1F00
        bne .clear
        sep #$20
        .a8
        phk
        plb
        lda #$80
        sta $2100                   ; forced blank
        stz $4200                   ; no NMI yet
        stz $2121
        stz $2122
        stz $2122
        jsr case_init
        lda #$0F
        sta $2100                   ; the display on: the backdrop's colour
        lda #$81
        sta $4200                   ; the NMI, and the pads read by themselves
main_loop:
        lda FLAG
        beq main_loop
        stz FLAG
        jsr case_frame
        bra main_loop

nmi:
        rep #$30
        .a16
        .i16
        pha
        phx
        phy
        phb
        phd
        lda #$0000
        tcd
        sep #$20
        .a8
        phk
        plb
        lda $4210                   ; the NMI acknowledged
        lda #$01
        sta FLAG
        rep #$20
        .a16
        inc FRAMES
        sep #$20
        .a8
        jsr case_nmi
        stz $2121
        lda STATE
        sta $2122
        lda STATE+1
        and #$7F
        sta $2122
        rep #$30
        .a16
        pld
        plb
        ply
        plx
        pla
        rti
        .a8

no_interrupt:
        rti

stuck:
        bra stuck
