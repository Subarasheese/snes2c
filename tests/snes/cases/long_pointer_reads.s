; quirk: data read through 24-bit pointers in the direct page (LDA [dp],Y), the pointers taken from a table of long
; quirk: addresses in another bank
; frames: 90
; expect-c: bus_read16\(\(t\d+ \+ 2u\) & 0xFFFFFFu\)

case_init:
        rts

case_frame:
        rep #$30
        .a16
        .i16
        lda FRAMES
        and #$0003
        sta z:$20
        asl a
        clc
        adc z:$20
        tax                         ; 3 * index: the long pointer's place
        lda f:pointers,x
        sta z:$10
        lda f:pointers+1,x
        sta z:$11
        ldy #$0002
        lda [$10],y
        clc
        adc STATE
        sta STATE
        sep #$20
        .a8
        rts

case_nmi:
        rts

        org $028000
pointers:
        dl data_a, data_b, data_c, data_a
data_a: dw $0001, $0010, $0100
data_b: dw $0002, $0020, $0200
data_c: dw $0003, $0030, $0300
