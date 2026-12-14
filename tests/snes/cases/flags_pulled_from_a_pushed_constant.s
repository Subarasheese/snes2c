; quirk: a routine that sets DB and P together from a constant it pushes (PEA $0089-like: PLB takes the low byte,
; quirk: PLP the high byte, here zero: 16-bit A and index registers, every flag clear) and then runs 16-bit code
; quirk: before returning: its widths after the PLP are the constant's, so it returns, and its caller goes on
; frames: 60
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
        lda f:FRAMES
        jsl copy
        lda SAVED               ; (after the call: what the copy left)
        clc
        adc f:STATE
        sta f:STATE
        sep #$20
        .a8
        rts

copy:
        .a16
        .i16
        php
        phb
        pea $0000               ; DB 0, and P with every flag clear
        plb
        plp
        asl a
        adc #$1234
        sta SAVED
        plb
        plp
        rtl
