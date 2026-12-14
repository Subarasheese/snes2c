; quirk: a routine that saves its data bank and S (PHB; TSC; STA $12), points S at a table in work RAM on one of two
; quirk: ways (LDA #const; TCS), fills it with pushes of bytes and words in a loop, pulls one back, puts S back from
; quirk: the saved word (LDA $12; TCS), pulls its data bank and returns: the C keeps S in memory in between, its
; quirk: pushes the table's bytes, and the routine is C, not code the core runs; each push takes the time of one
; quirk: write to work RAM, no more (the H/V counters latched right after it are kept)
; frames: 90
; forbid-c: core_call\(

case_init:
        rts

case_frame:
        rep #$30
        .a16
        .i16
        jsr fill_table
        sep #$20
        .a8
        lda f:$002137           ; (latch the H/V counters: where the beam is says how long the fill took)
        lda f:$00213C
        sta f:STATE+2
        lda f:$00213C
        sta f:STATE+3
        rep #$20
        .a16
        lda f:WORK+$40
        clc
        adc f:WORK+$32
        eor f:WORK+$3C
        sta f:STATE
        sep #$30
        .a8
        .i8
        rts

case_nmi:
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
