cmake_minimum_required(VERSION 3.20)
project(dng-sdk LANGUAGES CXX)

include(GNUInstallDirs)
find_package(JPEG REQUIRED)
find_package(ZLIB REQUIRED)
find_package(Threads REQUIRED)

# Match Skia's DNG build, which excludes the validator and optional XMP support.
file(GLOB dng_sources CONFIGURE_DEPENDS dng_sdk/source/dng_*.cpp)
list(FILTER dng_sources EXCLUDE REGEX "/dng_(validate|xmp|xmp_sdk)\\.cpp$")
set(dng_definitions
    UNIX_ENV=1
    qDNGBigEndian=0
    qDNGReportErrors=0
    qDNGThreadSafe=1
    qDNGUseLibJPEG=1
    qDNGUseXMP=0
    qDNGValidate=0
    qDNGValidateTarget=1
)

add_library(dng_sdk SHARED ${dng_sources})
set_target_properties(dng_sdk PROPERTIES SOVERSION 1)
target_compile_definitions(dng_sdk PUBLIC ${dng_definitions})
target_compile_definitions(dng_sdk PRIVATE NDEBUG)
target_link_libraries(dng_sdk PRIVATE JPEG::JPEG ZLIB::ZLIB Threads::Threads)
target_link_options(dng_sdk PRIVATE "LINKER:-z,defs")

install(TARGETS dng_sdk LIBRARY DESTINATION "${CMAKE_INSTALL_LIBDIR}")
install(DIRECTORY dng_sdk/source/ DESTINATION "${CMAKE_INSTALL_INCLUDEDIR}/dng-sdk"
        FILES_MATCHING PATTERN "*.h")

string(JOIN " -D" dng_cflags ${dng_definitions})
file(GENERATE OUTPUT "${CMAKE_CURRENT_BINARY_DIR}/dng-sdk.pc" CONTENT
"prefix=${CMAKE_INSTALL_PREFIX}
libdir=\${prefix}/${CMAKE_INSTALL_LIBDIR}
includedir=\${prefix}/${CMAKE_INSTALL_INCLUDEDIR}/dng-sdk

Name: DNG SDK
Description: Adobe Digital Negative SDK
Version: ${DNG_SDK_VERSION}
Libs: -L\${libdir} -ldng_sdk
Cflags: -I\${includedir} -D${dng_cflags}
")
install(FILES "${CMAKE_CURRENT_BINARY_DIR}/dng-sdk.pc"
        DESTINATION "${CMAKE_INSTALL_LIBDIR}/pkgconfig")
