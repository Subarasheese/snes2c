; quirk: an object's routine that takes the object's address in A, makes it D (TCD) and goes on at the address the
; quirk: object keeps (pushed, then RTS), or counts down a wait; the code there sleeps by storing its own return
; quirk: address in the object (PLA; STA) and returning to the routine's caller, which sets D again. The core runs
; quirk: the routine, which returns with the D it set: the C takes that D
; frames: 120
; expect-c: core_call_d\(

OBJECT      equ WORK+$40        ; +1 the wait, +2 the address it goes on at (less one)

case_init:
        rep #$20
        .a16
        lda #first-1
        sta OBJECT+2
        sep #$20
        .a8
        stz OBJECT+1
        rts

case_nmi:
        rts

case_frame:
        rep #$20
        .a16
        lda #OBJECT
        sep #$20
        .a8
        jsr object
        rep #$20
        .a16
        tdc                     ; (the object's address, as the routine left D)
        clc
        adc f:STATE
        sta f:STATE
        lda #$0000
        tcd
        sep #$20
        .a8
        rts

object:
        .a8
        tcd
        lda $01
        bne tick
        lda $03
        pha
        lda $02
        pha
        rts
tick:
        dec $01
        rts

sleep:                          ; A frames: on at the caller's next instruction after them
        sta $01
        pla
        sta $02
        pla
        sta $03
        rts

first:
        lda f:STATE+1
        inc a
        sta f:STATE+1
        lda #$02
        jsr sleep
        lda f:STATE+1
        eor #$55
        sta f:STATE+1
        lda #$01
        jsr sleep
        jmp first
