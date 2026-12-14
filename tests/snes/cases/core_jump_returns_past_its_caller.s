; quirk: a jump through a table in RAM (JMP (a,X)) that nothing shows the targets of, made by a routine called by
; quirk: JSR from another: the code it goes to drops that routine's return address (PLA) and returns (RTS) to the
; quirk: caller's caller, past the code after the JSR; on other frames it returns as usual. A second such jump is
; quirk: made by a routine called by JSL, whose code returns by RTL as usual: that is no return past its caller
; frames: 90
; expect-c: core_left_caller\(

TABLE       equ WORK+$10        ; two code addresses the init writes, computed
SEEN        equ WORK+$20
FAR         equ WORK+$30        ; two more, for a routine called by JSL

case_init:
        rep #$30
        .a16
        .i16
        lda #(normal-$100)
        clc
        adc #$0100
        sta TABLE
        lda #(dropping-$100)
        clc
        adc #$0100
        sta TABLE+2
        lda #(far_a-$100)
        clc
        adc #$0100
        sta FAR
        lda #(far_b-$100)
        clc
        adc #$0100
        sta FAR+2
        sep #$20
        .a8
        rts

case_nmi:
        rts

case_frame:
        rep #$30
        .a16
        .i16
        stz SEEN
        jsl far
        jsr middle
        lda SEEN
        clc
        adc f:STATE
        sta f:STATE
        sep #$20
        .a8
        rts

middle:
        .a16
        jsr pick
        lda SEEN                ; (skipped when the code dropped pick's return address)
        ora #$0100
        sta SEEN
        rts

pick:
        lda f:FRAMES
        and #$0002
        tax
        jmp (TABLE,x)

far:
        lda f:FRAMES
        and #$0002
        tax
        jmp (FAR,x)

far_a:
        inc SEEN
        rtl

far_b:
        inc SEEN
        inc SEEN
        rtl

normal:
        lda #$0001
        sta SEEN
        rts

dropping:
        lda #$0002
        sta SEEN
        pla
        rts
