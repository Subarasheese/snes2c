; quirk: 16-bit A saved a byte at a time (8-bit PHA, XBA, PHA) and taken back the same way (PLA, XBA, PLA) around
; quirk: code that changes it: the function puts A back, as a PHA and PLA of all of it would
; frames: 90
; expect-c: a \+= 0x102u;
; forbid-c: core_(table_)?call\(

case_init:
        rts

case_frame:
        rep #$20
        .a16
        lda STATE
        sep #$20
        .a8
        jsr scramble
        rep #$20
        .a16
        clc
        adc #$0102                  ; A as it was before the call
        sta STATE
        sep #$20
        .a8
        rts

scramble:
        pha
        xba
        pha
        lda FRAMES
        eor #$5A
        sta WORK
        xba
        lda #$77
        sta WORK+1
        pla
        xba
        pla
        rts

case_nmi:
        rts
