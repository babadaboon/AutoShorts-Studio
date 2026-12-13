#import <Cocoa/Cocoa.h>
#import <WebKit/WebKit.h>

@interface AppDelegate : NSObject <NSApplicationDelegate, NSWindowDelegate, WKUIDelegate, WKNavigationDelegate>
@property (strong, nonatomic) NSWindow *window;
@property (strong, nonatomic) WKWebView *webView;
@property (copy, nonatomic) NSString *targetURL;
@end

@implementation AppDelegate

- (void)applicationDidFinishLaunching:(NSNotification *)notification {
    NSRect screenRect = [[NSScreen mainScreen] visibleFrame];
    CGFloat winWidth = MIN(1380.0, screenRect.size.width * 0.94);
    CGFloat winHeight = MIN(860.0, screenRect.size.height * 0.92);
    CGFloat originX = screenRect.origin.x + (screenRect.size.width - winWidth) / 2.0;
    CGFloat originY = screenRect.origin.y + (screenRect.size.height - winHeight) / 2.0;

    NSRect frame = NSMakeRect(originX, originY, winWidth, winHeight);
    NSWindowStyleMask style = NSWindowStyleMaskTitled |
                              NSWindowStyleMaskClosable |
                              NSWindowStyleMaskMiniaturizable |
                              NSWindowStyleMaskResizable |
                              NSWindowStyleMaskFullSizeContentView;

    self.window = [[NSWindow alloc] initWithContentRect:frame
                                              styleMask:style
                                                backing:NSBackingStoreBuffered
                                                  defer:NO];
    [self.window setTitle:@"AutoShorts Studio"];
    [self.window setTitleVisibility:NSWindowTitleHidden];
    [self.window setTitlebarAppearsTransparent:YES];
    [self.window setAppearance:[NSAppearance appearanceNamed:NSAppearanceNameDarkAqua]];
    [self.window setMinSize:NSMakeSize(1040, 660)];
    [self.window setBackgroundColor:[NSColor colorWithCalibratedRed:0.086 green:0.086 blue:0.094 alpha:1.0]];
    [self.window setDelegate:self];

    WKWebViewConfiguration *config = [[WKWebViewConfiguration alloc] init];
    self.webView = [[WKWebView alloc] initWithFrame:[[self.window contentView] bounds] configuration:config];
    [self.webView setAutoresizingMask:NSViewWidthSizable | NSViewHeightSizable];
    [self.webView setUIDelegate:self];
    [self.webView setNavigationDelegate:self];

    [self.window setContentView:self.webView];

    NSURL *url = [NSURL URLWithString:self.targetURL];
    if (url) {
        [self.webView loadRequest:[NSURLRequest requestWithURL:url]];
    }

    [self.window makeKeyAndOrderFront:nil];
    [NSApp activateIgnoringOtherApps:YES];
}

- (WKWebView *)webView:(WKWebView *)webView
createWebViewWithConfiguration:(WKWebViewConfiguration *)configuration
   forNavigationAction:(WKNavigationAction *)navigationAction
        windowFeatures:(WKWindowFeatures *)windowFeatures {
    NSURL *targetURL = navigationAction.request.URL;
    if (targetURL) {
        [[NSWorkspace sharedWorkspace] openURL:targetURL];
    }
    return nil;
}

- (void)windowWillClose:(NSNotification *)notification {
    [NSApp terminate:nil];
}

- (BOOL)applicationShouldTerminateAfterLastWindowClosed:(NSApplication *)sender {
    return YES;
}

@end

int main(int argc, const char * argv[]) {
    @autoreleasepool {
        NSString *urlStr = @"http://127.0.0.1:8080";
        if (argc > 1) {
            urlStr = [NSString stringWithUTF8String:argv[1]];
        }
        NSApplication *app = [NSApplication sharedApplication];
        [app setActivationPolicy:NSApplicationActivationPolicyRegular];
        AppDelegate *delegate = [[AppDelegate alloc] init];
        delegate.targetURL = urlStr;
        [app setDelegate:delegate];
        [app run];
    }
    return 0;
}
