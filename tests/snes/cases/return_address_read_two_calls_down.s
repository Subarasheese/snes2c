; quirk: a routine called by JSL that calls another by JSR, which reads the first one's return address past its
; quirk: own (LDA 3,S; LDA 5,S: the address the JSL's caller goes on at, and the byte above it, of that caller's
; quirk: own return address) and stores them for later: the bytes are the addresses the calls push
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
        jsr script
        lda SAVED
        clc
        adc f:STATE
        eor SAVED+2
        sta f:STATE
        sep #$20
        .a8
        rts

script:
        .a16
        lda f:FRAMES
        and #$0001
        beq other
        jsl mark
        rts
other:
        nop
        jsl mark
        rts

mark:
        ldx #$0001
        jsr note
        rtl

note:
        lda 3,s                 ; where mark's caller goes on, less one
        ina
        ina
        sta SAVED
        lda 5,s                 ; its bank, and the low byte of the return address above it
        sta SAVED+2
        rts
