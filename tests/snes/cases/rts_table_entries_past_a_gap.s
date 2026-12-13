; quirk: a jump by pushing a table's entry and returning (LDA table,Y; PHA; ...; RTS), the table read through the
; quirk: DB its caller sets; entries 2 and 3 are small numbers no index takes, and the index does take entry 4;
; quirk: the same code reads a parallel table right after it (LDA table2,Y), where the first table ends
; frames: 90
; expect-c: switch \(
; forbid-c: core_(table_)?call\(

case_init:
        rts

case_frame:
        phb
        lda #$02
        pha
        plb                         ; DB: bank 2, where the tables are
        rep #$30
        .a16
        .i16
        lda f:FRAMES
        and #$0003
        cmp #$0002
        bcc small
        lda #$0004                  ; indices 0, 1 and 4
small:
        asl a
        tay
        jsl run_handler
        sep #$20
        .a8
        plb
        rts

case_nmi:
        rts

        org $018000
run_handler:
        .a16
        jsr dispatch
        rtl

dispatch:
        lda a:$A000,y
        pha
        lda a:$A00A,y               ; the parallel table: where the first one ends
        sta f:WORK
        rts

handler_0:
        lda f:STATE
        inc a
        sta f:STATE
        rts
handler_1:
        lda f:STATE
        eor #$0300
        sta f:STATE
        rts
handler_4:
        lda f:STATE
        clc
        adc f:WORK
        sta f:STATE
        rts

        org $01A000             ; other data at the tables' address in the routine's own bank
        dw $0004, $1234, $0004, $0000, $0000

        org $02A000
        dw handler_0-1, handler_1-1, $0003, $0004, handler_4-1
        dw $0010, $0020, $0030, $0040, $0050
