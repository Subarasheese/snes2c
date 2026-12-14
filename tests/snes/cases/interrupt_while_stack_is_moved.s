; quirk: a routine that points S at a table and fills it with pushes, called over and over until the NMI comes:
; quirk: the NMI then arrives while S is in the table, and what it and its handler push (K, PC, P, the registers
; quirk: the handler saves) land in the table and below it, as on the console
; frames: 90
; forbid-c: core_call\(

SEEN        equ WORK+$60        ; the frame count the loop started with

case_init:
        rts

case_nmi:
        rts

case_frame:
        rep #$30
        .a16
        .i16
        lda f:FRAMES
        sta f:SEEN
again:
        jsr fill_table
        lda f:WORK+$40
        clc
        adc f:STATE
        sta f:STATE
        lda f:FRAMES
        cmp f:SEEN
        beq again
        sep #$30
        .a8
        .i8
        rts

fill_table:                     ; WORK+$30..WORK+$41 from the frame count, by pushes in a loop
        .a16
        .i16
        phb
        tsc
        sta $12
        lda f:FRAMES
        and #$0001
        beq low_table
        lda #WORK+$41
        tcs
        bra filled_from
low_table:
        lda #WORK+$3F
        tcs
filled_from:
        ldx #$0005
        lda f:FRAMES
fill:
        pha
        sep #$20
        .a8
        pha
        rep #$20
        .a16
        eor #$5A3C
        inc a
        dex
        bne fill
        pla
        lda $12
        tcs
        plb
        rts
