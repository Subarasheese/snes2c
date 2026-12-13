; quirk: two routines that end by jumping to each other (a tail call each way) until a count runs out: the jumps
; quirk: go round between functions
; frames: 90
; forbid-c: goto 
; forbid-c: core_(table_)?call\(

case_init:
        rts

case_frame:
        lda FRAMES
        and #$07
        sta WORK
        jsr ping
        rts

ping:
        lda STATE
        clc
        adc #$03
        sta STATE
        dec WORK
        bmi .done
        jmp pong
.done:
        rts

pong:
        lda STATE+1
        eor #$11
        sta STATE+1
        dec WORK
        bmi .done
        jmp ping
.done:
        rts

case_nmi:
        rts
