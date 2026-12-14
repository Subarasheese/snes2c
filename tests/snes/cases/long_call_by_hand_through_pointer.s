; quirk: a long call made by hand through a pointer in RAM: PHK, PEA the return address less one, the task's
; quirk: state loaded into the pointer, then JML (pointer); each state ends with RTL, which comes back after the
; quirk: jump. Most states store the next one as an immediate, but one computes it (a base plus 0 or 32, by the
; quirk: frame count): the two states it goes to are code nothing else shows, and run on the core, the others as C.
; quirk: One of those reads the return address the call pushed by hand (LDA 1,S): the core finds it on the stack.
; quirk: It also pulls that address, makes a long call and pushes it back: the call's return is not the state's
; frames: 120
; expect-c: known_target\(
; expect-c: core_jump\(

NEXT        equ WORK+$10        ; the task's state: the word the jump goes through, and its bank
POINTER     equ WORK+$20

case_init:
        rep #$20
        .a16
        lda #state_a
        sta NEXT
        sep #$20
        .a8
        rts

case_nmi:
        rts

case_frame:
        rep #$30
        .a16
        .i16
        phk
        pea back-1
        lda NEXT
        sta POINTER
        sep #$20
        .a8
        lda #$00
        sta POINTER+2
        rep #$20
        .a16
        jml [POINTER]
back:
        lda f:STATE
        clc
        adc NEXT
        sta f:STATE
        sep #$30
        .a8
        .i8
        rep #$10
        .i16
        rts

state_a:
        .a16
        .i16
        lda f:STATE
        inc a
        sta f:STATE
        lda #state_b
        sta NEXT
        rtl

state_b:
        lda f:STATE
        eor #$0550
        sta f:STATE
        lda f:FRAMES            ; the next state: one of two, 32 bytes apart, by the frame count
        and #$0002
        asl a
        asl a
        asl a
        asl a
        clc
        adc #state_c
        sta NEXT
        rtl

state_c:
        lda f:STATE
        asl a
        adc #$0003
        sta f:STATE
        lda #state_a
        sta NEXT
        rtl
        nop
        nop
        nop
        nop
        nop
        nop
        nop
        nop
        nop
        nop
        nop
        nop
        nop

state_d:
        lda f:STATE
        sec
        sbc #$0011
        clc
        adc 1,s                 ; (the return address pushed by hand, less one)
        sta f:STATE
        plx                     ; (its low word off the stack over a call)
        jsl turn
        phx
        lda #state_a
        sta NEXT
        rtl

turn:
        lda f:STATE
        eor #$00F0
        sta f:STATE
        rtl
