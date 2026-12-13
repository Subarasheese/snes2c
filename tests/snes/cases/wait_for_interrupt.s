; quirk: the frame's code waits for the NMI with WAI rather than polling: the C waits where the CPU does
; frames: 90
; expect-c: wait_for_interrupt\(\);

case_init:
        rts

case_frame:
        lda STATE
        clc
        adc #$07
        sta STATE
        wai                         ; the next NMI: the skeleton's loop then sees FLAG
        lda STATE+1
        eor FRAMES
        sta STATE+1
        rts

case_nmi:
        rts
