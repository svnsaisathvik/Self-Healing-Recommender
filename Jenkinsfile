// CI/CD pipeline for the movie recommender.
//
// Runs on every push to GitHub (webhook -> ngrok -> Jenkins; job setting
// "GitHub hook trigger for GITScm polling"):
//
//   Checkout -> Test -> Build image -> Ansible tools -> Push & deploy
//
// Jenkins holds only the Vault deployer AppRole (credentials vault-role-id and
// vault-secret-id). The Docker Hub token stays in Vault: Ansible reads it,
// pushes the image, and logs out again.
pipeline {
    agent any

    triggers {
        githubPush()
    }

    options {
        timestamps()
        disableConcurrentBuilds()                       // one deploy at a time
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

        stage('Push & deploy') {
            // Ansible: Docker Hub token from Vault -> push -> rolling update on
            // minikube -> waits until /version reports this build.
            steps {
                withCredentials([
                    string(credentialsId: 'vault-role-id',   variable: 'VAULT_ROLE_ID'),
                    string(credentialsId: 'vault-secret-id', variable: 'VAULT_SECRET_ID'),
                ]) {
                    dir('ansible') {
                        sh '''
                            "$ANSIBLE_VENV/bin/ansible-playbook" -i inventory.ini deploy.yml \
                                -e image_tag="$IMAGE_TAG" -e image_source=dockerhub
                        '''
                    }
                }
            }
        }
    }

    post {
        success {
            echo "Deployed ${IMAGE_TAG} (commit ${env.SHORT_COMMIT})"
        }
        always {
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
