; quirk: a routine that jumps through a table by pushing the entry and returning (LDA table,Y; PHA; RTS), the table
; quirk: read through DB, which its caller sets to another bank than the routine's: the table is in the bank the
; quirk: calls give DB, not in the routine's own (which holds other data at that address)
; frames: 90
; expect-c: switch \(
; forbid-c: core_(table_)?call\(
; expect-log: tables read through the data bank callers give

case_init:
        rts

case_frame:
        phb
        lda #$02
        pha
        plb                         ; DB: bank 2, where the table is
        rep #$30
        .a16
        .i16
        lda f:FRAMES
        and #$0003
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
run_handler:                    ; Y: twice the handler's number; DB: the table's bank
        .a16
        jsr dispatch
        rtl

dispatch:
        lda a:$A000,y
        pha
        rts

handler_0:
        lda f:STATE
        inc a
        sta f:STATE
        rts
handler_1:
        lda f:STATE
        clc
        adc #$0011
        sta f:STATE
        rts
handler_2:
        lda f:STATE
        eor #$0300
        sta f:STATE
        rts
handler_3:
        lda f:STATE
        asl a
        sta f:STATE
        rts

        org $01A000             ; other data at the table's address in the routine's own bank
        dw $0004, $1234, $0004, $0000

        org $02A000
        dw handler_0-1, handler_1-1, handler_2-1, handler_3-1
