#ifndef X2_DATA_H
#define X2_DATA_H

#import <UIKit/UIKit.h>

/* The program's data on this device (x2/data.json in the app bundle, written by tools/program.py: what lies at its top level).
 * While watched, a zip put into the app's folder, which the Files app shows, is extracted into Documents/assets and deleted. */
@interface X2Data : NSObject
@property(nonatomic, readonly) BOOL present, busy;
@property(nonatomic, readonly) float progress;
@property(nonatomic, readonly, copy) NSString *status;      /* one line */
@property(nonatomic, readonly, copy) NSString *problem;     /* why the last archive was not taken, or nil */
@property(nonatomic, copy) void (^changed)(void);           /* on the main thread */
+ (instancetype)dataOfProgram;      /* nil when the program has no data of its own */
+ (NSString *)guide;
+ (void)openFolder;
- (void)watch;
- (void)stop;
@end

/* The text in the device's language: Chinese or English. */
NSString *x2_text(NSString *zh, NSString *en);

#endif
