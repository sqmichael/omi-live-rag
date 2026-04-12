import faiss
import os


def check_faiss():
    index_path = "../data/faiss.index"
    if os.path.exists(index_path):
        index = faiss.read_index(index_path)
        print(f"FAISS document index size: {index.ntotal}")
    else:
        print("faiss.index not found")

    people_index_path = "../data/faiss_people.index"
    if os.path.exists(people_index_path):
        index = faiss.read_index(people_index_path)
        print(f"FAISS people index size: {index.ntotal}")
    else:
        print("faiss_people.index not found")


check_faiss()
