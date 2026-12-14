; quirk: a routine that takes S into A (TSC; INA), stores it, and falls into a loop whose first instruction loads A
; quirk: again: on the way down A still holds the stack's address, on the way round (after a call) it does not, and
; quirk: nothing reads it there either way
; frames: 90
; forbid-c: core_call\(

SAVED       equ WORK+$10

case_init:
        rts

case_nmi:
        rts

case_frame:
        rep #$30
        .a16
        .i16
        ldx #$0003
        tsc
        ina
        sta SAVED
loop:
        lda f:FRAMES
        jsr mix
        dex
        bne loop
        lda SAVED
        eor f:STATE
        sta f:STATE
        sep #$20
        .a8
        rts

mix:
        .a16
        clc
        adc f:STATE
        asl a
        sta f:STATE
        rts
