; quirk: an 8-bit PHX and PLX around code that changes X: the 16-bit X the caller has is put back (its high byte
; quirk: zero, as 8-bit index registers make it)
; frames: 90
; expect-c: a = x \+ unk_7E0004;

case_init:
        rts

case_frame:
        rep #$10
        .i16
        ldx FRAMES
        sep #$10
        .i8
        jsr keep_x
        rep #$30
        .a16
        .i16
        txa
        clc
        adc STATE
        sta STATE
        sep #$20
        .a8
        rts

keep_x:
        .a8
        .i8
        phx
        ldx #$42
        stx WORK
        plx
        rts

case_nmi:
        rts
