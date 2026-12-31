#ifndef X2_NOTICE_H
#define X2_NOTICE_H

#import <UIKit/UIKit.h>

/* The notice (host/notice.txt, compiled in) fills the screen as a dense watermark.  The Metal backend sets it into every image it
 * shows (x2_show_ps in graphics/x2_present.metal), from this tile: RG8, malloc'ed, red is the coverage, green 255. */
uint8_t *x2_notice_tile(uint32_t *w, uint32_t *h, float *scale);

/* The same over a view that is not drawn by that backend: the settings screen and the text log.  Touches pass through. */
void x2_notice_cover(UIView *view);

#endif
