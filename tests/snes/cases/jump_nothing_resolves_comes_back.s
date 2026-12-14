; quirk: a routine that ends by a jump through a pointer no analysis can follow (kept scrambled in RAM, put back by
; quirk: EOR before the JMP (abs)): the core runs the code it jumps to, which comes back by its RTS, so the loop
; quirk: after the routine's call in the caller is code, not a tail call
; frames: 90
; expect-c: core_jump\(
; forbid-c: core_call\(
; expect-c: for \(|while \(|do$

POINTER     equ $0010
SCRAMBLED   equ $0012           ; the handlers' addresses, each EOR $5A5A

case_init:
        rep #$30
        .a16
        .i16
        ldx #$0000
.fill:  lda handlers,x
        eor #$5A5A
        sta SCRAMBLED,x
        inx
        inx
        cpx #$0008
        bne .fill
        sep #$20
        .a8
        rts

case_frame:
        rep #$30
        .a16
        .i16
        ldx #$0000
.each:  phx
        txa
        clc
        adc FRAMES
        and #$0003
        asl a
        jsr dispatch
        plx
        inx
        cpx #$0005
        bne .each
        sep #$20
        .a8
        rts

dispatch:
        .a16
        tax
        lda SCRAMBLED,x
        eor #$5A5A
        sta POINTER
        jmp (POINTER)

handlers:
        dw handler_0, handler_1, handler_2, handler_3

handler_0:
        inc STATE
        rts
handler_1:
        lda STATE
        clc
        adc #$0011
        sta STATE
        rts
handler_2:
        lda STATE
        eor #$0300
        sta STATE
        rts
handler_3:
        asl STATE
        rts

case_nmi:
        rts
