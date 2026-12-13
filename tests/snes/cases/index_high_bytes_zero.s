; quirk: a function entered with 8-bit index registers widens them (REP #$10): their high bytes are zero there,
; quirk: whatever they held before the SEP that narrowed them
; frames: 90
; expect-c: x = \(uint8_t\)unk_7E0002;

case_init:
        rts

case_frame:
        rep #$10
        .i16
        ldx #$1234
        ldy #$5678
        sep #$10
        .i8
        ldx FRAMES
        ldy #$03
        jsr widen
        rep #$10
        .i16
        rts

widen:
        rep #$30
        .a16
        .i16
        txa
        sta WORK
        tya
        clc
        adc WORK
        adc STATE
        sta STATE
        sep #$30
        .a8
        .i8
        rts

case_nmi:
        rts
