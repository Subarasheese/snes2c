; quirk: a routine in work RAM that the core runs (its caller rewrites its operand before each call) and that
; quirk: leaves DB changed (MVN sets DB to its destination bank, $7F); the caller then reads through DB: the C
; quirk: takes the DB the routine left
; frames: 90
; expect-c: core_register\(4\)

case_init:
        sep #$20
        .a8
        lda #$54                    ; MVN $7F,$01 at $0140, then RTS
        sta $0140
        lda #$7F
        sta $0141
        lda #$01
        sta $0142
        lda #$60
        sta $0143
        rts

case_frame:
        phb
        rep #$30
        .a16
        .i16
        lda f:FRAMES
        and #$0001
        inc a                       ; the source bank: 1 or 2 by frame
        sep #$20
        .a8
        sta $0142
        rep #$20
        .a16
        lda #$000F
        ldx #$8000
        ldy #$2000
        jsr $0140
        lda a:$2004                 ; DB is $7F here: $7F2004, what the move copied
        clc
        adc f:STATE
        sta f:STATE
        sep #$30
        .a8
        .i8
        plb
        rts

case_nmi:
        rts

        org $018000
        dw $1111, $2222, $3333, $4444, $5555, $6666, $7777, $8888

        org $028000
        dw $0101, $0202, $0303, $0404, $0505, $0606, $0707, $0808
