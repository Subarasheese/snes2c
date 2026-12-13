; quirk: an IRQ from the V timer in the middle of the frame, whose handler changes the state the frame's code reads
; quirk: and writes: the C takes it where a block starts, as the lazy reference does
; frames: 120
; vector irq = irq_handler
; expect-c: snes_read8\(TIMEUP\)

case_init:
        lda #$70
        sta $4209                   ; V timer: line $70
        stz $420A
        rts

case_frame:
        lda #$A1
        sta $4200                   ; NMI, V-timer IRQ, the pads
        cli
        ldx #$0000
.busy:  lda STATE
        clc
        adc WORK
        sta STATE
        inx
        cpx #$0300
        bne .busy
        sei
        rts

irq_handler:
        rep #$30
        pha
        sep #$20
        .a8
        lda $4211                   ; acknowledged
        inc WORK
        rep #$30
        .a16
        pla
        rti
        .a8

case_nmi:
        rts
