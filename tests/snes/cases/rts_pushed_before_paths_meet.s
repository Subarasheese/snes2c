; quirk: a jump made by pushing a table's entry and returning, where the push comes before a branch and the paths
; quirk: meet again at the RTS (LDA table,Y; PHA; ...; BEQ to the RTS, the other path running more code to the
; quirk: same RTS); a call comes before it, so the code up to the RTS does not start at the routine's entry, and
; quirk: the table is read through DB, which the routine's caller set to another bank than the routine's
; frames: 90
; expect-c: switch \(
; forbid-c: core_(table_)?call\(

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
        jsr count
        lda a:$A000,y
        pha
        lda f:FRAMES
        and #$0004
        beq go
        lda f:STATE
        eor #$8000
        sta f:STATE
go:
        rts                         ; to the handler pushed above, on either path

count:
        lda f:WORK
        inc a
        sta f:WORK
        rts

handler_0:
        lda f:STATE
        inc a
        sta f:STATE
        rtl
handler_1:
        lda f:STATE
        clc
        adc #$0011
        sta f:STATE
        rtl
handler_2:
        lda f:STATE
        eor #$0300
        sta f:STATE
        rtl
handler_3:
        lda f:STATE
        asl a
        sta f:STATE
        rtl

        org $01A000             ; other data at the table's address in the routine's own bank
        dw $0004, $1234, $0004, $0000

        org $02A000
        dw handler_0-1, handler_1-1, handler_2-1, handler_3-1
