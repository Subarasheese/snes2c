; quirk: a routine that can return with a 16-bit A only on a way its loop counter rules out (the counter starts at
; quirk: 2, and the way with 16 bits goes round again through SEP #$20), called twice by 8-bit code whose bytes
; quirk: read with a 16-bit A as other instructions, pulls with no pushes among them: both misread ways are cut
; quirk: together, and the caller is C
; frames: 120
; forbid-c: core_call\(

COUNT       equ WORK+$10
SUM         equ WORK+$12
BITS        equ WORK+$14

case_init:
        rts

case_nmi:
        rts

case_frame:                     ; 8-bit A, 16-bit X
        jsr probe
        lda #$01                ; (with a 16-bit A: LDA #$4801, then PLA with nothing pushed)
        pha
        pla
        clc
        adc STATE
        sta STATE
        jsr probe
        lda #$02
        pha
        pla
        eor STATE+1
        sta STATE+1
        rts

probe:
        .a8
        lda #$02
        sta COUNT
        stz BITS
        rep #$20
        .a16
        lda f:FRAMES
        and #$0003
        beq skip                ; (with a 16-bit A, but COUNT is 2: the loop goes round once more)
loop:
        rep #$21
        .a16
        lda SUM
        adc f:FRAMES
        sta SUM
        sep #$20
        .a8
        lda SUM
        cmp #$70
        bcc over
skip:
        inc BITS
over:
        asl BITS
        dec COUNT
        bne loop
        lda BITS
        clc
        adc STATE
        sta STATE
        rts
