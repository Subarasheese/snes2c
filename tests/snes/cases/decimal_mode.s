; quirk: decimal mode: ADC and SBC with D set, in 8 and 16 bits, their carry kept between frames
; frames: 120
; expect-c: rt_adc8\(a, 7u, 0u, 1u\)
; expect-c: rt_sbc16\(.*, 1u\)

case_init:
        rts

case_frame:
        sed
        sep #$20
        .a8
        lda WORK
        clc
        adc #$07
        sta WORK
        lda WORK+1
        adc #$00
        sta WORK+1
        rep #$20
        .a16
        lda WORK+2
        sec
        sbc #$0199
        sta WORK+2
        lda STATE
        adc WORK
        sta STATE
        sep #$20
        .a8
        cld
        rts

case_nmi:
        rts
