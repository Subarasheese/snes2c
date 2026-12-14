; quirk: a loop that reads a table by its long address in a fast bank (LDA $80xxxx,X, the console set for the fast
; quirk: ROM at $420D) and stores to work RAM by an absolute address, in a routine called with two data banks ($00
; quirk: and $7E): the read costs 6 cycles each time, as its own address says, whichever the data bank is
; frames: 90
; forbid-c: core_call\(

COPY        equ WORK+$20

case_init:
        lda #$01
        sta $420D               ; the fast ROM
        rts

case_nmi:
        rts

case_frame:
        jsr copy                ; DB $00
        phb
        lda #$7E
        pha
        plb
        jsr copy                ; DB $7E: the same work RAM
        plb
        lda f:$002137           ; (latch the H/V counters: where the beam is says how long the copies took)
        lda f:$00213C
        clc
        adc STATE
        sta STATE
        lda f:$00213C
        lda COPY+3
        eor STATE+1
        sta STATE+1
        rts

copy:
        .a8
        sep #$10
        .i8
        ldx #$40
again:
        lda f:table+$800000,x
        sta COPY,x
        dex
        bne again
        rep #$10
        .i16
        rts

table:
        db $11, $32, $53, $74, $95, $B6, $D7, $F8, $19, $3A, $5B, $7C, $9D, $BE, $DF, $F0
        db $21, $42, $63, $84, $A5, $C6, $E7, $08, $29, $4A, $6B, $8C, $AD, $CE, $EF, $00
        db $31, $52, $73, $94, $B5, $D6, $F7, $18, $39, $5A, $7B, $9C, $BD, $DE, $FF, $10
        db $41, $62, $83, $A4, $C5, $E6, $07, $28, $49, $6A, $8B, $AC, $CD, $EE, $0F, $20
        db $51
