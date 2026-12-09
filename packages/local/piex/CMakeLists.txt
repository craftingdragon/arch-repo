cmake_minimum_required(VERSION 3.20)
project(piex LANGUAGES CXX)

include(GNUInstallDirs)

add_library(piex SHARED
    piex/src/binary_parse/cached_paged_byte_array.cc
    piex/src/binary_parse/range_checked_byte_ptr.cc
    piex/src/image_type_recognition/image_type_recognition_lite.cc
    piex/src/piex.cc
    piex/src/tiff_directory/tiff_directory.cc
    piex/src/tiff_parser.cc
)
set_target_properties(piex PROPERTIES SOVERSION 0)
target_include_directories(piex PRIVATE piex)
target_compile_definitions(piex PRIVATE NDEBUG BREAK_IF_DEBUGGING_AND_OUT_OF_RANGE)
target_link_options(piex PRIVATE "LINKER:-z,defs")

install(TARGETS piex LIBRARY DESTINATION "${CMAKE_INSTALL_LIBDIR}")
install(FILES piex/src/piex.h piex/src/piex_types.h
        DESTINATION "${CMAKE_INSTALL_INCLUDEDIR}/piex/src")

file(GENERATE OUTPUT "${CMAKE_CURRENT_BINARY_DIR}/piex.pc" CONTENT
"prefix=${CMAKE_INSTALL_PREFIX}
libdir=\${prefix}/${CMAKE_INSTALL_LIBDIR}
includedir=\${prefix}/${CMAKE_INSTALL_INCLUDEDIR}/piex

Name: PIEX
Description: Preview Image Extractor for camera RAW files
Version: ${PIEX_VERSION}
Libs: -L\${libdir} -lpiex
Cflags: -I\${includedir}
")
install(FILES "${CMAKE_CURRENT_BINARY_DIR}/piex.pc"
        DESTINATION "${CMAKE_INSTALL_LIBDIR}/pkgconfig")
