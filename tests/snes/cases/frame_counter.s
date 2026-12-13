; quirk: the skeleton alone: a frame counter kept in the state, which the backdrop's colour shows
; frames: 60
; expect-c: \+ 0x123u;

case_init:
        rts

case_frame:
        rep #$20
        .a16
        lda STATE
        clc
        adc #$0123
        sta STATE
        sep #$20
        .a8
        rts

case_nmi:
        rts
