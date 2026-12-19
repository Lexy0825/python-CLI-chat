import socket
import threading
import sys

# Funzione per ricevere i messaggi dal server
def receive_messages(client_socket):
    while True:
        try:
            data = client_socket.recv(1024)
            if data:
                message = data.decode()
                
                # Se il server dice che l'utente è stato bannato, interrompi l'invio di messaggi
                if "sei stato bannato" in message.lower():
                    sys.stdout.write("\rSei stato bannato dal server. Non puoi più inviare messaggi.\n")
                    sys.stdout.flush()
                    break  # Chiudi la connessione

                # Stampa il messaggio ricevuto
                sys.stdout.write("\r")  # Sposta il cursore all'inizio della riga
                sys.stdout.write(f"{message}\n")  # Aggiunge un newline alla fine del messaggio
                sys.stdout.flush()
                
                # Mostra il prompt "Tu:" solo se necessario
                if not message.startswith("Nickname cambiato"):
                    sys.stdout.write("Tu: ")
                    sys.stdout.flush()
        except Exception as e:
            print(f"\nErrore durante la ricezione: {e}")
            break

def start_client():
    client_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server_ip = '192.168.1.14'  # Sostituisci con l'indirizzo IP del server
    server_port = 16161

    try:
        # Connessione al server
        client_socket.connect((server_ip, server_port))
        print(f"Connesso al server {server_ip} sulla porta {server_port}")

        # Ricevi il messaggio che richiede il nickname
        prompt = client_socket.recv(1024).decode()
        print(prompt, end="")  # Mostra il messaggio ricevuto dal server per il nickname
        
        # Chiedi all'utente di inserire un nickname
        nickname = input()  # L'utente inserisce il nickname
        client_socket.sendall(nickname.encode())  # Invia il nickname al server

        # Avvia un thread per ricevere messaggi senza bloccare l'input dell'utente
        threading.Thread(target=receive_messages, args=(client_socket,), daemon=True).start()

        # Aggiungi manualmente il prompt all'inizio
        sys.stdout.write("Tu: ")
        sys.stdout.flush()

        while True:
            message = input()  # Mantieni sempre il prompt "Tu: "

            if message.lower() == 'exit':
                break  # Termina la connessione

            if message.startswith("/nickname-modify"):
                # Mandiamo il comando al server per cambiare il nickname
                client_socket.sendall(message.encode())
                sys.stdout.write("Tu: ")  # Mantieni il prompt "Tu:" dopo aver inviato un comando
                sys.stdout.flush()
                continue  # Non inviare messaggi aggiuntivi al server dopo il comando
            
            if message.startswith("/ban"):
                # Mandiamo il comando di ban al server con IP e codice admin
                client_socket.sendall(message.encode())
                sys.stdout.write("Tu: ")  # Mantieni il prompt "Tu:" dopo aver inviato un comando
                sys.stdout.flush()
                continue  # Non inviare messaggi aggiuntivi al server dopo il comando

            # Invia il messaggio al server senza includere il prompt
            client_socket.sendall(message.encode())
            sys.stdout.write("Tu: ")  # Mantieni il prompt "Tu:" dopo aver inviato un messaggio normale
            sys.stdout.flush()

    except Exception as e:
        print(f"Errore: {e}")
    finally:
        client_socket.close()
        print("Connessione chiusa.")

if __name__ == "__main__":
    start_client()
