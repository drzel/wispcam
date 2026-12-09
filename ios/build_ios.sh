#!/bin/sh
# Builds the WispCam iPhone app on a Mac over ssh, for App Store Connect / TestFlight:
# the project is copied across, xcodebuild archives it unsigned (an ssh session can't open
# the login keychain), and the export step signs it in Apple's cloud with the App Store
# Connect API key. UPLOAD=1 also sends the .ipa to App Store Connect (TestFlight).
#
#   ios/build_ios.sh                 # archive + export + validate
#   UPLOAD=1 ios/build_ios.sh        # ... and upload
#   BUILD=7 UPLOAD=1 ios/build_ios.sh
#
# Needs WISPCAM_MAC (user@host of the Mac), KEY_ID and ISSUER (an App Store Connect API
# key), from the environment or from ios/build.env (not in git). The key itself is
# expected at ~/.appstoreconnect/private_keys/AuthKey_$KEY_ID.p8 on the Mac.
# To build for your own phone instead, open ios/WispCam.xcodeproj in Xcode.
set -e
cd "$(dirname "$0")"
[ -f build.env ] && . ./build.env
: "${WISPCAM_MAC:?set WISPCAM_MAC=user@mac}" "${KEY_ID:?set KEY_ID}" "${ISSUER:?set ISSUER}"
MAC="$WISPCAM_MAC"
BUILD="${BUILD:-$(date +%y%m%d%H%M)}"  # each upload needs a higher build number than the last

tar -cf - --exclude=./build_ios.sh --exclude=./build.env . |
  ssh -o BatchMode=yes "$MAC" 'rm -rf ~/wispcam-ios/ios && mkdir -p ~/wispcam-ios/ios && cd ~/wispcam-ios/ios && tar -xf -'

ssh -o BatchMode=yes "$MAC" "UPLOAD='${UPLOAD:-0}' KEY_ID=$KEY_ID ISSUER=$ISSUER BUILD=$BUILD sh -s" <<'R'
set -e
cd ~/wispcam-ios
rm -rf WispCam.xcarchive export
xcodebuild -project ios/WispCam.xcodeproj -scheme WispCam -configuration Release \
  -destination "generic/platform=iOS" -archivePath ~/wispcam-ios/WispCam.xcarchive archive \
  CURRENT_PROJECT_VERSION="$BUILD" \
  CODE_SIGNING_ALLOWED=NO CODE_SIGNING_REQUIRED=NO CODE_SIGN_IDENTITY="" > archive.log 2>&1 ||
  { grep -E "error:" archive.log | sort -u | head -20; echo "archive failed: ~/wispcam-ios/archive.log"; exit 1; }
echo "archived build $BUILD"
xcodebuild -exportArchive -archivePath WispCam.xcarchive -exportPath export \
  -exportOptionsPlist ios/ExportOptions.plist -allowProvisioningUpdates \
  -authenticationKeyPath ~/.appstoreconnect/private_keys/AuthKey_$KEY_ID.p8 -authenticationKeyID $KEY_ID \
  -authenticationKeyIssuerID $ISSUER > export.log 2>&1 ||
  { grep -E "error:|Error" export.log | sort -u | head -20; echo "export failed: ~/wispcam-ios/export.log"; exit 1; }
ls -la export/WispCam.ipa
xcrun altool --validate-app -f export/WispCam.ipa -t ios --apiKey $KEY_ID --apiIssuer $ISSUER 2>&1 | grep -E "VERIFY|rror" || true
if [ "$UPLOAD" = 1 ]; then
  xcrun altool --upload-app -f export/WispCam.ipa -t ios --apiKey $KEY_ID --apiIssuer $ISSUER 2>&1 | grep -E "UPLOAD|Delivery UUID|rror"
fi
R
