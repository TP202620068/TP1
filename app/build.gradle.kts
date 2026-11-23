import java.io.ByteArrayOutputStream
import javax.inject.Inject
import org.gradle.api.DefaultTask
import org.gradle.api.GradleException
import org.gradle.api.file.DirectoryProperty
import org.gradle.api.provider.ListProperty
import org.gradle.api.provider.Property
import org.gradle.api.tasks.Input
import org.gradle.api.tasks.InputDirectory
import org.gradle.api.tasks.Internal
import org.gradle.api.tasks.OutputDirectory
import org.gradle.api.tasks.TaskAction
import org.gradle.process.ExecOperations
import org.gradle.api.file.FileSystemOperations

plugins {
    alias(libs.plugins.android.application)
    alias(libs.plugins.kotlin.compose)
}

abstract class CargoNdkTask @Inject constructor(private val exec: ExecOperations) : DefaultTask() {
    @get:Internal abstract val crateDirectory: DirectoryProperty
    @get:Internal abstract val ndkDirectory: DirectoryProperty
    @get:Internal abstract val cargoTargetDirectory: DirectoryProperty
    @get:OutputDirectory abstract val outputDirectory: DirectoryProperty
    @get:Input abstract val abis: ListProperty<String>
    @get:Input abstract val api: Property<Int>
    @get:Input abstract val release: Property<Boolean>
    @get:Input abstract val cargoNdkVersion: Property<String>

    init {
        outputs.upToDateWhen { false }
    }

    @TaskAction fun buildNative() {
        val cargoPath = File(System.getProperty("user.home"), ".cargo/bin/cargo").let {
            if (it.exists()) it.absolutePath else "cargo"
        }
        val crate = crateDirectory.get().asFile
        if (!crate.resolve("Cargo.lock").isFile) {
            throw GradleException("Missing anydoc-jni/Cargo.lock. See dependency setup in ANYDOC_INTEGRATION.md.")
        }
        val version = ByteArrayOutputStream()
        exec.exec {
            workingDir(crate)
            commandLine(cargoPath, "ndk", "--version")
            standardOutput = version
        }
        if (version.toString(Charsets.UTF_8.name()).trim() != "cargo-ndk ${cargoNdkVersion.get()}") {
            throw GradleException("Install cargo-ndk ${cargoNdkVersion.get()} with --locked before building.")
        }
        val output = outputDirectory.get().asFile
        if (output.exists() && !output.deleteRecursively()) throw GradleException("Cannot clear Cargo JNI staging output")
        val arguments = mutableListOf(cargoPath, "ndk")
        abis.get().forEach { arguments += listOf("-t", it) }
        arguments += listOf("--platform", api.get().toString(), "-o", output.absolutePath, "build", "--locked", "--lib")
        if (release.get()) arguments += "--release"
        exec.exec {
            workingDir(crate)
            commandLine(arguments)
            environment("ANDROID_NDK_HOME", ndkDirectory.get().asFile.absolutePath)
            environment("CARGO_TARGET_DIR", cargoTargetDirectory.get().asFile.absolutePath)
            environment("CARGO_TARGET_AARCH64_LINUX_ANDROID_RUSTFLAGS", "-C link-arg=-Wl,-z,max-page-size=16384")
        }
        abis.get().forEach { abi ->
            val directory = output.resolve(abi)
            if (!directory.resolve("libtp1_anydoc.so").isFile) throw GradleException("Missing AnyDoc library for $abi")
            // Dependency cdylibs are side outputs; this wrapper only links Android system libraries.
            directory.listFiles().orEmpty().filter { it.name != "libtp1_anydoc.so" }.forEach {
                if (!it.delete()) throw GradleException("Cannot remove unused native staging output: ${it.name}")
            }
        }
    }
}

val nativeAbis = listOf("arm64-v8a")
val releaseInstrumentation = providers.gradleProperty("tp1.releaseInstrumentation").map(String::toBoolean).getOrElse(false)
val nativeDependenciesOffline = if (gradle.startParameter.isOffline) "ON" else "OFF"

android {
    namespace = "com.example.tp1"
    ndkVersion = "30.0.16248370"
    compileSdk {
        version = release(37)
    }

    defaultConfig {
        applicationId = "com.example.tp1"
        minSdk = 33
        ndk { abiFilters += nativeAbis }
        externalNativeBuild {
            cmake {
                arguments += "-DANDROID_STL=c++_shared"
                arguments += "-DTP1_NATIVE_OFFLINE=$nativeDependenciesOffline"
                targets += "tp1_llama"
            }
        }
        targetSdk = 37
        versionCode = 1
        versionName = "1.0"

        testInstrumentationRunner = "androidx.test.runner.AndroidJUnitRunner"
        // Model/setup suites require explicit selection and an override of this exclusion.
        testInstrumentationRunnerArguments["notAnnotation"] = "com.example.tp1.inference.ManualInference"
    }

    buildTypes {
        debug {
            externalNativeBuild {
                cmake {
                    // Keep Android debugging and native symbols without unoptimized inference.
                    arguments += listOf("-DCMAKE_BUILD_TYPE=RelWithDebInfo", "-DTP1_LLAMA_TEST_HOOKS=ON")
                }
            }
        }
        release {
            externalNativeBuild { cmake { arguments += "-DTP1_LLAMA_TEST_HOOKS=${if (releaseInstrumentation) "ON" else "OFF"}" } }
            if (releaseInstrumentation) {
                signingConfig = signingConfigs.getByName("debug")
                proguardFile("release-instrumentation-rules.pro")
                testProguardFile("release-instrumentation-rules.pro")
            }
            proguardFiles(getDefaultProguardFile("proguard-android-optimize.txt"), "proguard-rules.pro")
            optimization {
                enable = true
                // The separate test APK calls shared runtime APIs that app-only shrinking can remove.
                packageScope = if (releaseInstrumentation) setOf("com.example.tp1.extraction.**", "com.example.tp1.inference.**", "com.example.tp1.chat.**", "com.example.tp1.indexing.**", "com.example.tp1.search.**")
                    else setOf("androidx.**", "kotlin.**", "kotlinx.**", "com.example.tp1.extraction.**", "com.example.tp1.inference.**", "com.example.tp1.chat.**", "com.example.tp1.indexing.**", "com.example.tp1.search.**")
            }
        }
    }
    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_11
        targetCompatibility = JavaVersion.VERSION_11
    }
    buildFeatures {
        compose = true
    }
    testOptions {
        animationsDisabled = true
    }
    testBuildType = if (releaseInstrumentation) "release" else "debug"
    externalNativeBuild {
        cmake {
            path = file("src/main/cpp/CMakeLists.txt")
            version = "3.31.6"
        }
    }
}

val prepareNativeDependencies = tasks.register<Exec>("prepareNativeDependencies") {
    group = "build setup"
    description = "Downloads missing native sources at the pinned commits."
    val executable = if (System.getProperty("os.name").startsWith("Windows")) "cmake.exe" else "cmake"
    val cmake = androidComponents.sdkComponents.sdkDirectory.get().asFile
        .resolve("cmake/${android.externalNativeBuild.cmake.version}/bin/$executable")
    commandLine(cmake.absolutePath, "-DTP1_NATIVE_OFFLINE=$nativeDependenciesOffline", "-P",
        layout.projectDirectory.file("src/main/cpp/NativeDependencies.cmake").asFile.absolutePath)
}

/** Ship source/runtime notices without copying or modifying dependency sources. */
abstract class LlamaNoticesTask @Inject constructor(private val files: FileSystemOperations) : DefaultTask() {
    @get:InputDirectory abstract val llamaDirectory: DirectoryProperty
    @get:InputDirectory abstract val kleidiaiDirectory: DirectoryProperty
    @get:Internal abstract val ndkDirectory: DirectoryProperty
    @get:OutputDirectory abstract val outputDirectory: DirectoryProperty

    init { outputs.upToDateWhen { false } }

    @TaskAction fun stage() {
        val llama = llamaDirectory.get().asFile
        val kleidiai = kleidiaiDirectory.get().asFile
        val runtimeNotice = ndkDirectory.get().asFile.resolve("NOTICE.toolchain")
        for (required in listOf(llama.resolve("LICENSE"),
                kleidiai.resolve("LICENSES/Apache-2.0.txt"), kleidiai.resolve("LICENSES/BSD-3-Clause.txt"), runtimeNotice)) {
            if (!required.isFile) throw GradleException("Missing native dependency notice: $required")
        }
        files.sync {
            into(outputDirectory)
            into("native-notices/llama.cpp") { from(llama) { include("LICENSE", "vendor/**/LICENSE*", "vendor/**/COPYING*") } }
            into("native-notices/kleidiai") { from(kleidiai.resolve("LICENSES")) }
            into("native-notices/ndk") { from(runtimeNotice) }
        }
    }
}

val nativeApi = requireNotNull(android.defaultConfig.minSdk)
val selectedNdk = androidComponents.sdkComponents.ndkDirectory
androidComponents.onVariants { variant ->
    val notices = tasks.register<LlamaNoticesTask>("stageLlamaNotices${variant.name.replaceFirstChar { it.uppercaseChar() }}") {
        dependsOn(prepareNativeDependencies)
        llamaDirectory.set(rootProject.layout.projectDirectory.dir("third_party/llama.cpp"))
        kleidiaiDirectory.set(rootProject.layout.projectDirectory.dir("third_party/kleidiai"))
        ndkDirectory.set(selectedNdk)
        outputDirectory.set(layout.buildDirectory.dir("generated/llama-notices/${variant.name}/assets"))
    }
    requireNotNull(variant.sources.assets).addGeneratedSourceDirectory(notices, LlamaNoticesTask::outputDirectory)
    val producer = tasks.register<CargoNdkTask>("buildAnyDoc${variant.name.replaceFirstChar { it.uppercaseChar() }}") {
        crateDirectory.set(layout.projectDirectory.dir("src/main/rust/anydoc-jni"))
        ndkDirectory.set(selectedNdk)
        cargoTargetDirectory.set(layout.buildDirectory.dir("intermediates/anydoc/${variant.name}/cargo-target"))
        outputDirectory.set(layout.buildDirectory.dir("generated/anydoc/${variant.name}/jniLibs"))
        abis.set(nativeAbis)
        api.set(nativeApi)
        release.set(variant.buildType == "release")
        cargoNdkVersion.set("4.1.2")
    }
    requireNotNull(variant.sources.jniLibs).addGeneratedSourceDirectory(producer, CargoNdkTask::outputDirectory)
}

dependencies {
    implementation(platform(libs.androidx.compose.bom))
    implementation(libs.androidx.activity.compose)
    implementation(libs.androidx.compose.material3)
    implementation(libs.androidx.compose.material.icons.extended)
    implementation(libs.androidx.compose.ui)
    implementation(libs.androidx.compose.ui.graphics)
    implementation(libs.androidx.compose.ui.tooling.preview)
    implementation(libs.androidx.core.ktx)
    implementation(libs.androidx.lifecycle.runtime.ktx)
    implementation(libs.mlkit.text.recognition)
    testImplementation(libs.junit)
    androidTestImplementation(platform(libs.androidx.compose.bom))
    androidTestImplementation(libs.androidx.compose.ui.test.junit4)
    androidTestImplementation(libs.androidx.espresso.core)
    androidTestImplementation(libs.androidx.junit)
    debugImplementation(libs.androidx.compose.ui.test.manifest)
    if (releaseInstrumentation) add("releaseImplementation", libs.androidx.compose.ui.test.manifest)
    debugImplementation(libs.androidx.compose.ui.tooling)
}
