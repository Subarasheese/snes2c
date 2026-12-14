; quirk: an NMI handler that calls a routine which points S at a table, fills it with pushes and puts S back from
; quirk: where it saved it (TSC; STA, ... LDA; TCS), then reads S itself (TSC): after the handler's RTI, S is where
; quirk: the interrupt found it, so each NMI's handler has the same S
; frames: 90
; forbid-c: core_call\(

case_init:
        rts

case_frame:
        rts

case_nmi:                       ; called with 8-bit A, 16-bit X
        rep #$30
        .a16
        .i16
        jsr fill_table
        tsc                     ; (the handler's S: the same in every NMI)
        eor f:WORK+$40
        sta f:STATE
        sep #$20
        .a8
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
