// CI/CD pipeline for the movie recommender.
//
// Runs on every push to GitHub (webhook -> ngrok -> Jenkins; job setting
// "GitHub hook trigger for GITScm polling"):
//
//   Checkout -> Test -> Build image -> Ansible tools -> Platform services
//   -> Deploy canary -> Canary analysis -> Promote
//
// A new build first runs on ONE canary pod beside the stable pods. The canary
// gate compares its logs with stable's for 2 minutes (error rate, p95 latency,
// KS test, Isolation Forest) and answers PROMOTE or ABORT. PROMOTE rolls the
// build out to every pod; ABORT removes the canary and fails the build, so
// users stay on the previous version.
//
// Jenkins holds only the Vault deployer AppRole (credentials vault-role-id and
// vault-secret-id). The Docker Hub token stays in Vault: Ansible reads it,
// pushes the image, and logs out again.

// Runs one Ansible playbook from ansible/ with the Vault AppRole in its environment.
def playbook(String args) {
    withCredentials([
        string(credentialsId: 'vault-role-id',   variable: 'VAULT_ROLE_ID'),
        string(credentialsId: 'vault-secret-id', variable: 'VAULT_SECRET_ID'),
    ]) {
        dir('ansible') {
            sh "\"\$ANSIBLE_VENV/bin/ansible-playbook\" -i inventory.ini ${args}"
        }
    }
}

pipeline {
    agent any

    triggers {
        githubPush()
    }

    options {
        timestamps()
        disableConcurrentBuilds()                       // one release at a time
        buildDiscarder(logRotator(numToKeepStr: '20'))
        timeout(time: 30, unit: 'MINUTES')
    }

    environment {
        IMAGE_NAME   = 'recommender'
        IMAGE_TAG    = "build-${BUILD_NUMBER}"          // also the APP_VERSION shown on the page
        ANSIBLE_VENV = "${JENKINS_HOME}/venvs/ansible"
        LC_ALL       = 'C.UTF-8'                        // Ansible needs a UTF-8 locale
    }

    stages {
        stage('Checkout') {
            steps {
                checkout scm
                sh 'rm -f canary-verdict.json'          // never archive a previous build's verdict
                script {
                    env.SHORT_COMMIT = env.GIT_COMMIT.substring(0, 7)
                }
            }
        }

        stage('Test') {
            // The Dockerfile's test stage runs pytest; any failing test fails the build here.
            steps {
                sh 'docker build --target test --label built-by=jenkins -t "$IMAGE_NAME:test-$BUILD_NUMBER" app/'
            }
        }

        stage('Build image') {
            steps {
                sh '''
                    docker build --target runtime --label built-by=jenkins \
                        --build-arg APP_VERSION="$IMAGE_TAG" \
                        --build-arg GIT_COMMIT="$SHORT_COMMIT" \
                        -t "$IMAGE_NAME:$IMAGE_TAG" app/
                '''
            }
        }

        stage('Ansible tools') {
            // A venv kept in JENKINS_HOME; created on the first run, then only topped up.
            steps {
                sh '''
                    [ -x "$ANSIBLE_VENV/bin/python" ] || python3 -m venv "$ANSIBLE_VENV"
                    "$ANSIBLE_VENV/bin/pip" install --quiet --disable-pip-version-check -r ansible/requirements.txt
                    "$ANSIBLE_VENV/bin/ansible-galaxy" collection install -r ansible/requirements.yml > /dev/null
                '''
            }
        }

        stage('Platform services') {
            // Canary gate + traffic generator. Each image is rebuilt (and the gate's
            // tests re-run) only when its source folder changed since the last push.
            steps {
                playbook 'platform.yml -e image_source=dockerhub'
            }
        }

        stage('Deploy canary') {
            // Push build-N, run it on one canary pod beside the unchanged stable pods.
            steps {
                playbook 'deploy.yml -e image_tag="$IMAGE_TAG" -e image_source=dockerhub -e deploy_track=canary'
            }
        }

        stage('Canary analysis') {
            // Waits (at least 2 minutes) for the gate's verdict. ABORT removes the
            // canary and fails the build with the gate's reason.
            steps {
                playbook 'canary-verdict.yml -e image_tag="$IMAGE_TAG"'
            }
        }

        stage('Promote') {
            // Rolling update of every stable pod to build-N; the canary goes back to 0.
            steps {
                playbook 'deploy.yml -e image_tag="$IMAGE_TAG" -e image_source=dockerhub -e deploy_track=stable'
            }
        }
    }

    post {
        success {
            echo "Released ${IMAGE_TAG} (commit ${env.SHORT_COMMIT}) after the canary gate said PROMOTE"
        }
        always {
            archiveArtifacts artifacts: 'canary-verdict.json', allowEmptyArchive: true
            // Remove this run's test image and older Jenkins-built images; the
            // cluster pulls any version it needs from Docker Hub.
            sh '''
                docker image rm "$IMAGE_NAME:test-$BUILD_NUMBER" > /dev/null 2>&1 || true
                docker image ls --filter label=built-by=jenkins --format '{{.Repository}}:{{.Tag}}' \
                    | grep -v ":$IMAGE_TAG\\$" | xargs -r docker image rm > /dev/null 2>&1 || true
                docker image prune --force > /dev/null 2>&1 || true
            '''
        }
    }
}
