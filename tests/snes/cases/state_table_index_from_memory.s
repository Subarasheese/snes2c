; quirk: objects' handlers jumped to through a table indexed by each object's state (LDA state,X; ASL; TAX; LDA
; quirk: table,X; STA ptr; JMP (ptr)), the states stepped by INC: no store writes the later states, so every entry of
; quirk: the table is a target, not only the state the stores write
; frames: 120
; checks: on
; expect-c: switch \(
; forbid-c: core_(table_)?call\(

POINTER     equ $0010
OBJECTS     equ $0200           ; four objects of 4 bytes: state (word), timer (word)

case_init:
        rep #$30
        .a16
        .i16
        ldx #$0000
.init:  stz OBJECTS,x
        txa
        sta OBJECTS+2,x             ; timers staggered
        inx
        inx
        inx
        inx
        cpx #$0010
        bne .init
        sep #$20
        .a8
        rts

case_frame:
        rep #$30
        .a16
        .i16
        ldx #$0000
.each:  phx
        jsr run_object
        plx
        inx
        inx
        inx
        inx
        cpx #$0010
        bne .each
        sep #$20
        .a8
        rts

run_object:                     ; X: the object
        .a16
        lda OBJECTS,x
        phx
        asl a
        tax
        lda states,x
        plx
        sta POINTER
        jmp (POINTER)

states:
        dw state_0, state_1, state_2, state_3

state_0:
        lda STATE
        clc
        adc #$0001
        sta STATE
        bra step
state_1:
        lda STATE
        eor #$0110
        sta STATE
        bra step
state_2:
        lda STATE
        clc
        adc #$0100
        sta STATE
        bra step
state_3:
        lda STATE
        asl a
        sta STATE
        stz OBJECTS,x               ; back to the first state
        rts
step:
        inc OBJECTS+2,x
        lda OBJECTS+2,x
        and #$0007
        bne .stay
        inc OBJECTS,x               ; the next state, every 8 frames
.stay:  rts

case_nmi:
        rts
