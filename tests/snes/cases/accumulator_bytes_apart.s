; quirk: A's bytes written apart (8-bit LDA, XBA, LDA) and then read whole in 16 bits: the value its two bytes came
; quirk: from
; frames: 90
; expect-c: AS16\(unk_7E0004\) \+= a \| \(b << 8\);

case_init:
        rts

case_frame:
        sep #$20
        .a8
        lda FRAMES
        xba
        lda STATE
        eor #$3C
        rep #$20
        .a16
        sta WORK
        clc
        adc STATE
        sta STATE
        sep #$20
        .a8
        rts

case_nmi:
        rts
