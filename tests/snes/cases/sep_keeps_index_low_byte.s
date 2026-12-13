; quirk: SEP #$10 on an index register that still holds the value the function was entered with: only its low byte
; quirk: is kept, the high byte goes to zero
; frames: 90
; expect-c: y &= 0xFFu;

case_init:
        rts

case_frame:
        rep #$30
        .a16
        .i16
        lda FRAMES
        xba
        ora FRAMES
        tay
        jsr narrow_y
        rep #$30
        tya
        clc
        adc STATE
        sta STATE
        sep #$20
        .a8
        rts

narrow_y:
        .a16
        .i16
        sep #$10
        .i8
        rep #$10
        .i16
        rts

case_nmi:
        rts
