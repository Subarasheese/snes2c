; quirk: a scheduler that pushes a word, then calls a task's state by a long call made by hand (PHK; PEA; JML
; quirk: [pointer]); one state ends the scheduler's turn itself: it adds 5 to S (its own return address and the
; quirk: word the scheduler pushed) and returns with RTL, to the scheduler's caller. The scheduler and the states
; quirk: are C
; frames: 120
; expect-c: known_target\(
; forbid-c: core_call\(

NEXT        equ WORK+$10
POINTER     equ WORK+$20
TURNS       equ WORK+$30
WAITED      equ WORK+$32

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
        jsl scheduler
        lda TURNS
        clc
        adc WAITED
        adc f:STATE
        sta f:STATE
        sep #$20
        .a8
        rts

scheduler:
        .a16
        .i16
        stz TURNS
turn:
        pei ($02)               ; a word the states may read (the frame count)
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
        pla
        inc TURNS
        lda TURNS
        cmp #$0005
        bcc turn
        rtl

state_a:
        lda f:STATE
        inc a
        sta f:STATE
        lda #state_b
        sta NEXT
        rtl

state_b:
        lda 4,s                 ; the word the scheduler pushed
        eor f:STATE
        sta f:STATE
        lda #state_c
        sta NEXT
        rtl

state_c:                        ; ends the scheduler's turn: back to the scheduler's caller
        lda #state_a
        sta NEXT
        tsc
        clc
        adc #$0005
        tcs
        lda f:FRAMES            ; (code after the sum: still this routine's)
        lsr a
        bcc leave
        stz WAITED
wait:
        inc WAITED
        lda WAITED
        cmp #$0004
        bcc wait
leave:
        rtl
