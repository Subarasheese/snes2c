; quirk: object code run with D at each object's record (TCD from a table of records): its fields are direct page
; quirk: accesses, the same code for every object
; frames: 120
; expect-c: direct_read16\(dp, 2u\)

OBJECTS     equ $0200           ; four records of 16 bytes: position (word), speed (word)

case_init:
        rep #$30
        .a16
        .i16
        ldx #$0000
.init:  txa
        sta OBJECTS+2,x             ; speed: its offset
        inc a
        sta OBJECTS,x
        txa
        clc
        adc #$0010
        tax
        cpx #$0040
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
        lda record_base,x
        tcd
        jsr move_object
        plx
        inx
        inx
        cpx #$0008
        bne .each
        lda #$0000
        tcd
        lda OBJECTS
        clc
        adc OBJECTS+$10
        adc OBJECTS+$30
        sta STATE
        sep #$20
        .a8
        rts

move_object:                    ; D: the object's record
        .a16
        lda z:$00
        clc
        adc z:$02
        sta z:$00
        lda z:$02
        eor #$0001
        sta z:$02
        rts

record_base:
        dw OBJECTS, OBJECTS+$10, OBJECTS+$20, OBJECTS+$30

case_nmi:
        rts
