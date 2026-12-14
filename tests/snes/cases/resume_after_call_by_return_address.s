; quirk: a task that sleeps by a long call to a routine that reads its own return address (LDA 3,S two calls
; quirk: down), adds two and stores it as the task's next step; the task returns at once (RTL after the call),
; quirk: and the step after that RTL is code that runs only when the stored address is jumped to (JML [ptr])
; frames: 90
; expect-c: case 0x0080C2u:
; forbid-c: core_call\(

NEXT        equ WORK+$10        ; the task's next step, a long address
COUNT       equ WORK+$14

case_init:
        rep #$30
        .a16
        .i16
        stz NEXT
        stz NEXT+2
        sep #$20
        .a8
        rts

case_nmi:
        rts

case_frame:
        rep #$30
        .a16
        .i16
        jsl task
        lda COUNT
        clc
        adc f:STATE
        sta f:STATE
        sep #$20
        .a8
        rts

task:
        .a16
        .i16
        lda NEXT+1
        beq first
        jml [NEXT]
first:
        lda #$0001
        sta COUNT
        jsl sleep
        rtl
        inc COUNT               ; (run only from NEXT)
        jsl sleep
        rtl
        lda COUNT
        asl a
        sta COUNT
        jsl sleep
        rtl
        stz NEXT
        stz NEXT+2
        rtl

sleep:
        ldx #$0001
        jsr note
        rtl

note:
        lda 3,s                 ; where sleep's caller goes on, less one: after its RTL
        ina
        ina
        sta NEXT
        lda 5,s
        and #$00FF
        sta NEXT+2
        rts
